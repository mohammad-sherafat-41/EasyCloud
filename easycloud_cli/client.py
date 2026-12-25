"""Dual-mode HTTP client and secure config management for EasyCloud CLI."""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Any, Callable

DEFAULT_LOCAL_URL = "http://127.0.0.1:8090"
DEFAULT_CONFIG_PATH = Path.home() / ".config" / "easycloud" / "config.json"

REDACTED = "***REDACTED***"

_SECRET_KEY_RE = re.compile(
    r"(token|secret|password|passwd|session_cookie|mc_session|dash_session|cookie|authorization|api_key|bearer|credential)",
    re.IGNORECASE,
)


class EasyCloudError(Exception):
    """Error raised by EasyCloudClient with automatic secret redaction."""

    def __init__(
        self,
        message: str,
        status_code: int | None = None,
        details: Any = None,
    ) -> None:
        self.status_code = status_code
        self.details = redact_data(details) if details is not None else None
        super().__init__(redact_text(message))


def redact_text(text: str, extra_secrets: list[str] | None = None) -> str:
    """Redact Bearer tokens, mc_session/dash_session cookies, and explicit secrets."""
    if not text:
        return text
    cleaned = re.sub(
        r"(Bearer\s+)[A-Za-z0-9._~+/=-]+",
        rf"\1{REDACTED}",
        text,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(
        r"((?:mc_session|dash_session)=)[^;\s]+",
        rf"\1{REDACTED}",
        cleaned,
        flags=re.IGNORECASE,
    )
    if extra_secrets:
        for sec in extra_secrets:
            if sec and len(sec) >= 4:
                cleaned = cleaned.replace(sec, REDACTED)
    return cleaned


def redact_data(obj: Any) -> Any:
    """Recursively redact sensitive keys in dicts and lists."""
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            if _SECRET_KEY_RE.search(str(k)) and v not in (None, "", False, True):
                out[k] = REDACTED
            else:
                out[k] = redact_data(v)
        return out
    if isinstance(obj, list):
        return [redact_data(item) for item in obj]
    if isinstance(obj, str):
        return redact_text(obj)
    return obj


def get_config_path(config_path: str | Path | None = None) -> Path:
    """Resolve config path from argument, EASYCLOUD_CONFIG env, or default."""
    if config_path is not None:
        return Path(config_path).expanduser()
    env_path = os.environ.get("EASYCLOUD_CONFIG")
    if env_path:
        return Path(env_path).expanduser()
    return DEFAULT_CONFIG_PATH


def load_config(config_path: str | Path | None = None) -> dict[str, Any]:
    """Load EasyCloud CLI configuration JSON, returning {} if absent."""
    path = get_config_path(config_path)
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_config(config: dict[str, Any], config_path: str | Path | None = None) -> Path:
    """Persist configuration JSON with 0700 dir and 0600 file permissions."""
    path = get_config_path(config_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    payload = json.dumps(config, indent=2, ensure_ascii=False) + "\n"
    path.write_text(payload, encoding="utf-8")
    os.chmod(path, 0o600)
    return path


def is_local_url(url: str) -> bool:
    """Return True if URL points to localhost or loopback."""
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    return host in {"127.0.0.1", "localhost", "::1"}


class EasyCloudClient:
    """Dual-mode HTTP client supporting mc_session cookies, Bearer tokens, and local host auto-detect."""

    def __init__(
        self,
        base_url: str | None = None,
        token: str | None = None,
        session_cookie: str | None = None,
        cookie_name: str | None = None,
        config_path: str | Path | None = None,
        timeout: float = 15.0,
        urlopen_fn: Callable[..., Any] | None = None,
    ) -> None:
        self.config_path = get_config_path(config_path)
        self.config = load_config(self.config_path)
        self.timeout = timeout
        self._urlopen = urlopen_fn or urllib.request.urlopen

        env_url = os.environ.get("EASYCLOUD_URL")
        env_token = os.environ.get("EASYCLOUD_TOKEN")

        self.base_url: str = (
            (base_url or env_url or self.config.get("url") or "").rstrip("/")
        )
        self.token: str = token or env_token or self.config.get("token") or ""
        self.session_cookie: str = (
            session_cookie or self.config.get("session_cookie") or ""
        )
        self.cookie_name: str = (
            cookie_name or self.config.get("cookie_name") or "mc_session"
        )
        self.mode: str = self.config.get("mode") or (
            "local" if (self.base_url and is_local_url(self.base_url)) else "remote"
        )

    def _secrets_list(self) -> list[str]:
        return [s for s in (self.token, self.session_cookie) if s]

    def probe_local(self, url: str = DEFAULT_LOCAL_URL, timeout: float = 1.5) -> bool:
        """Check whether a local EasyCloud server is listening at http://127.0.0.1:8090."""
        target = url.rstrip("/") + "/api/status"
        req = urllib.request.Request(target, method="GET")
        try:
            with self._urlopen(req, timeout=timeout) as resp:
                return 200 <= getattr(resp, "status", 200) < 500
        except urllib.error.HTTPError as exc:
            # 401/403 still means EasyCloud server is alive locally
            return exc.code in (401, 403)
        except Exception:
            return False

    def ensure_url(self) -> str:
        """Resolve server URL, auto-detecting http://127.0.0.1:8090 when unconfigured."""
        if self.base_url:
            return self.base_url
        if self.probe_local(DEFAULT_LOCAL_URL):
            self.base_url = DEFAULT_LOCAL_URL
            self.mode = "local"
            return self.base_url
        raise EasyCloudError(
            "No EasyCloud server URL configured and local host "
            f"{DEFAULT_LOCAL_URL} is not reachable. Run `easycloud login --url <URL>`."
        )

    def _build_headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers: dict[str, str] = {
            "Accept": "application/json",
            "User-Agent": "easycloud-cli/0.1.0",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if self.session_cookie:
            if self.cookie_name != "mc_session":
                headers["Cookie"] = (
                    f"{self.cookie_name}={self.session_cookie}; "
                    f"mc_session={self.session_cookie}"
                )
            else:
                headers["Cookie"] = f"mc_session={self.session_cookie}"
        if extra:
            headers.update(extra)
        return headers

    def request(
        self,
        method: str,
        path: str,
        data: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        raw: bool = False,
    ) -> Any:
        """Send an HTTP request to EasyCloud and return decoded JSON (or raw bytes)."""
        base = self.ensure_url()
        url = base + (path if path.startswith("/") else "/" + path)
        if params:
            filtered = {k: v for k, v in params.items() if v is not None}
            if filtered:
                url += "?" + urllib.parse.urlencode(filtered)

        body_bytes: bytes | None = None
        req_headers = self._build_headers(headers)
        if data is not None:
            body_bytes = json.dumps(data, ensure_ascii=False).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json; charset=utf-8")

        req = urllib.request.Request(
            url,
            data=body_bytes,
            headers=req_headers,
            method=method.upper(),
        )
        try:
            with self._urlopen(req, timeout=self.timeout) as resp:
                raw_bytes = resp.read()
                self._capture_cookies(getattr(resp, "headers", None))
                if raw:
                    return raw_bytes
                if not raw_bytes:
                    return {}
                return json.loads(raw_bytes.decode("utf-8"))
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
            parsed_err: Any = err_body
            try:
                parsed_err = json.loads(err_body)
            except Exception:
                pass
            msg = (
                parsed_err.get("error")
                if isinstance(parsed_err, dict) and parsed_err.get("error")
                else f"HTTP {exc.code}: {exc.reason}"
            )
            raise EasyCloudError(
                redact_text(str(msg), self._secrets_list()),
                status_code=exc.code,
                details=parsed_err,
            ) from exc
        except urllib.error.URLError as exc:
            raise EasyCloudError(
                redact_text(f"Connection failed: {exc.reason}", self._secrets_list())
            ) from exc

    def _capture_cookies(self, resp_headers: Any) -> None:
        if not resp_headers:
            return
        get_all = getattr(resp_headers, "get_all", None)
        set_cookies = get_all("Set-Cookie") if get_all else []
        if not set_cookies and hasattr(resp_headers, "get"):
            val = resp_headers.get("Set-Cookie")
            if val:
                set_cookies = [val]
        for header_val in set_cookies:
            cookie = SimpleCookie()
            try:
                cookie.load(header_val)
            except Exception:
                continue
            for name in ("mc_session", "dash_session"):
                if name in cookie and cookie[name].value:
                    self.session_cookie = cookie[name].value
                    self.cookie_name = name
                    return

    def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        return self.request("GET", path, params=params)

    def post(self, path: str, data: dict[str, Any] | None = None) -> Any:
        return self.request("POST", path, data=data or {})

    def delete(self, path: str, params: dict[str, Any] | None = None) -> Any:
        return self.request("DELETE", path, params=params)

    def login(
        self,
        url: str | None = None,
        username: str | None = None,
        password: str | None = None,
        token: str | None = None,
        local: bool = False,
    ) -> dict[str, Any]:
        """Authenticate against local or remote EasyCloud and persist config (0600)."""
        if local:
            target_url = DEFAULT_LOCAL_URL
            self.mode = "local"
        elif url:
            target_url = url.rstrip("/")
            self.mode = "local" if is_local_url(target_url) else "remote"
        else:
            target_url = self.ensure_url()

        self.base_url = target_url
        user_info: dict[str, Any] | None = None

        if token:
            self.token = token
            self.session_cookie = ""
            try:
                me = self.get("/api/auth/me")
                user_info = me.get("user") if isinstance(me, dict) else None
            except EasyCloudError:
                if self.mode != "local":
                    raise
        elif username and password:
            self.token = ""
            res = self.post(
                "/api/auth/login",
                {"username": username, "password": password},
            )
            if isinstance(res, dict):
                user_info = res.get("user")
                if not self.session_cookie and res.get("token"):
                    self.session_cookie = str(res["token"])
                    self.cookie_name = "mc_session"
        elif self.mode == "local":
            # Local mode works without extra login friction if server allows or has local session
            try:
                me = self.get("/api/auth/me")
                user_info = me.get("user") if isinstance(me, dict) else None
            except EasyCloudError:
                user_info = {"username": "local", "mode": "local"}
        else:
            raise EasyCloudError(
                "Provide --token or --username/--password for remote login."
            )

        cfg = {
            "url": self.base_url,
            "mode": self.mode,
            "token": self.token,
            "session_cookie": self.session_cookie,
            "cookie_name": self.cookie_name,
            "username": (user_info or {}).get("username") or username or "",
        }
        save_config(cfg, self.config_path)
        self.config = cfg
        return {
            "ok": True,
            "url": self.base_url,
            "mode": self.mode,
            "auth_type": "bearer"
            if self.token
            else ("cookie" if self.session_cookie else "local"),
            "user": user_info,
            "config_path": str(self.config_path),
        }

    def logout(self) -> dict[str, Any]:
        """Revoke remote/local session and clear stored credentials."""
        if self.base_url and (self.session_cookie or self.token):
            try:
                self.post("/api/auth/logout", {})
            except EasyCloudError:
                pass
        self.token = ""
        self.session_cookie = ""
        cfg = {
            "url": self.base_url,
            "mode": self.mode,
            "token": "",
            "session_cookie": "",
            "cookie_name": "mc_session",
            "username": "",
        }
        save_config(cfg, self.config_path)
        self.config = cfg
        return {"ok": True, "logged_out": True}

    def whoami(self) -> dict[str, Any]:
        """Return current identity and connection metadata with secrets redacted."""
        url = self.ensure_url()
        auth_type = (
            "bearer"
            if self.token
            else ("cookie" if self.session_cookie else "none")
        )
        user: Any = None
        authenticated = False
        try:
            res = self.get("/api/auth/me")
            user = res.get("user") if isinstance(res, dict) else None
            authenticated = bool(user)
        except EasyCloudError as exc:
            if exc.status_code not in (401, 403):
                raise
        return redact_data(
            {
                "authenticated": authenticated,
                "mode": self.mode,
                "url": url,
                "auth_type": auth_type,
                "token_configured": bool(self.token),
                "session_configured": bool(self.session_cookie),
                "user": user,
                "config_path": str(self.config_path),
            }
        )

    def download_file(
        self, path: str, dest: str | Path, params: dict[str, Any] | None = None
    ) -> Path:
        """Download binary file from EasyCloud API to local destination."""
        data = self.request("GET", path, params=params, raw=True)
        out_path = Path(dest)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(data)
        return out_path
