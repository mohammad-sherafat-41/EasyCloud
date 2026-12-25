"""Comprehensive unit tests for EasyCloud CLI & TUI."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stdout
from email.message import Message
from pathlib import Path
from unittest.mock import patch

from easycloud_cli.client import (
    DEFAULT_LOCAL_URL,
    REDACTED,
    EasyCloudClient,
    load_config,
    redact_data,
    redact_text,
    save_config,
)
from easycloud_cli.main import main
from easycloud_cli.preflight import (
    detect_workspace,
    generate_random_subdomain,
    run_doctor,
    run_preflight,
    sync_workspace_repo,
)
from easycloud_cli.tui import fuzzy_filter, render_table, run_interactive_menu


class _FakeResponse:
    def __init__(self, payload, status: int = 200, headers: dict[str, str] | None = None):
        if isinstance(payload, (dict, list)):
            self._body = json.dumps(payload).encode("utf-8")
        elif isinstance(payload, bytes):
            self._body = payload
        else:
            self._body = str(payload).encode("utf-8")
        self.status = status
        msg = Message()
        for k, v in (headers or {}).items():
            msg.add_header(k, v)
        self.headers = msg

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class EasyCloudCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.config_path = self.tmp_path / "easycloud" / "config.json"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_config_permissions_0600_and_0700_dir(self) -> None:
        saved = save_config({"url": "https://cloud.example.com", "token": "tok-123"}, self.config_path)
        self.assertEqual(saved, self.config_path)
        file_mode = self.config_path.stat().st_mode & 0o777
        dir_mode = self.config_path.parent.stat().st_mode & 0o777
        self.assertEqual(file_mode, 0o600)
        self.assertEqual(dir_mode, 0o700)
        loaded = load_config(self.config_path)
        self.assertEqual(loaded["url"], "https://cloud.example.com")

    def test_secret_redaction_never_leaks_tokens_or_cookies(self) -> None:
        secret_tok = "mcp_live_supersecret_987654321"
        cookie_val = "sess_abcdef123456"
        text = f"Authorization: Bearer {secret_tok}; Cookie: mc_session={cookie_val}"
        redacted = redact_text(text)
        self.assertNotIn(secret_tok, redacted)
        self.assertNotIn(cookie_val, redacted)
        self.assertIn(REDACTED, redacted)

        nested = redact_data({
            "token": secret_tok,
            "session_cookie": cookie_val,
            "user": {"username": "alice", "api_key": "key-xyz"},
        })
        self.assertEqual(nested["token"], REDACTED)
        self.assertEqual(nested["session_cookie"], REDACTED)
        self.assertEqual(nested["user"]["api_key"], REDACTED)
        self.assertEqual(nested["user"]["username"], "alice")

    def test_local_host_autodetect_127_0_0_1_8090(self) -> None:
        seen_urls: list[str] = []

        def fake_urlopen(req, timeout=15.0):
            seen_urls.append(req.full_url)
            if req.full_url.endswith("/api/status"):
                return _FakeResponse({"ok": True, "k8s_ready": True})
            if req.full_url.endswith("/api/auth/me"):
                return _FakeResponse({"user": {"username": "local-admin", "role": "admin"}})
            return _FakeResponse({})

        client = EasyCloudClient(config_path=self.config_path, urlopen_fn=fake_urlopen)
        info = client.whoami()
        self.assertEqual(info["mode"], "local")
        self.assertEqual(info["url"], DEFAULT_LOCAL_URL)
        self.assertTrue(info["authenticated"])
        self.assertTrue(any(u.startswith(DEFAULT_LOCAL_URL) for u in seen_urls))

    def test_remote_login_mc_session_cookie_and_whoami_redaction(self) -> None:
        requests_log: list[tuple[str, str, dict[str, str]]] = []
        raw_session = "mc_secret_cookie_value_999"

        def fake_urlopen(req, timeout=15.0):
            headers = {k.lower(): v for k, v in req.header_items()}
            requests_log.append((req.get_method(), req.full_url, headers))
            if req.full_url.endswith("/api/auth/login"):
                return _FakeResponse(
                    {"ok": True, "user": {"username": "sherafat", "role": "admin"}},
                    headers={"Set-Cookie": f"mc_session={raw_session}; HttpOnly; Path=/"},
                )
            if req.full_url.endswith("/api/auth/me"):
                return _FakeResponse({"user": {"username": "sherafat", "role": "admin"}})
            if req.full_url.endswith("/api/auth/logout"):
                return _FakeResponse({"ok": True})
            return _FakeResponse({})

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = main([
                    "--config", str(self.config_path),
                    "login", "--url", "https://cloud.example.com",
                    "--username", "sherafat", "--password", "pw123",
                    "--json",
                ])
            self.assertEqual(rc, 0)
            self.assertEqual(self.config_path.stat().st_mode & 0o777, 0o600)
            self.assertNotIn(raw_session, buf.getvalue())

            buf_who = io.StringIO()
            with redirect_stdout(buf_who):
                rc = main(["whoami", "--config", str(self.config_path), "--json"])
            self.assertEqual(rc, 0)
            who = json.loads(buf_who.getvalue())
            self.assertTrue(who["authenticated"])
            self.assertEqual(who["auth_type"], "cookie")
            self.assertNotIn(raw_session, buf_who.getvalue())

            # Verify mc_session cookie was sent on /api/auth/me
            me_reqs = [r for r in requests_log if r[1].endswith("/api/auth/me")]
            self.assertTrue(me_reqs)
            self.assertIn(f"mc_session={raw_session}", me_reqs[-1][2].get("cookie", ""))

            # Logout clears credentials and preserves 0600
            buf_out = io.StringIO()
            with redirect_stdout(buf_out):
                rc = main(["--config", str(self.config_path), "logout", "--json"])
            self.assertEqual(rc, 0)
            self.assertEqual(load_config(self.config_path)["session_cookie"], "")
            self.assertEqual(self.config_path.stat().st_mode & 0o777, 0o600)

    def test_preflight_detect_sync_and_doctor_with_fix(self) -> None:
        save_config({"url": "https://cloud.example.com", "token": "tok-abc"}, self.config_path)
        os.chmod(self.config_path, 0o644)  # intentionally loose to test doctor --fix

        called_paths: list[str] = []

        def fake_urlopen(req, timeout=15.0):
            called_paths.append(req.full_url)
            if "/api/auth/me" in req.full_url:
                return _FakeResponse({"user": {"username": "admin"}})
            if "/api/workspace/preflight" in req.full_url:
                return _FakeResponse({
                    "ok": True,
                    "checks": [{"id": "github_token", "status": "ok", "message": "Token OK"}],
                })
            if "/api/workspace/detect" in req.full_url:
                return _FakeResponse({"ok": True, "detected": {"stack": "python"}})
            if "/api/workspace/sync-repo" in req.full_url:
                return _FakeResponse({"ok": True, "synced": True})
            return _FakeResponse({})

        client = EasyCloudClient(config_path=self.config_path, urlopen_fn=fake_urlopen)
        diag = run_doctor(client, fix=True)
        self.assertTrue(diag["ok"])
        self.assertEqual(self.config_path.stat().st_mode & 0o777, 0o600)
        self.assertTrue(any("/api/workspace/preflight" in p for p in called_paths))

        det = detect_workspace(client, path=".")
        self.assertEqual(det["detected"]["stack"], "python")
        syn = sync_workspace_repo(client, repo="owner/repo", branch="main")
        self.assertTrue(syn["synced"])

    def test_preflight_404_fallback_and_random_subdomain(self) -> None:
        def fake_urlopen(req, timeout=15.0):
            if "/api/workspace/preflight" in req.full_url:
                raise urllib.error.HTTPError(req.full_url, 404, "Not Found", Message(), io.BytesIO(b'{"error":"Not Found"}'))
            if "/api/status" in req.full_url:
                return _FakeResponse({"k8s_ready": True, "docker": True})
            if "/api/integrations" in req.full_url:
                return _FakeResponse({"integrations": [{"provider": "github", "name": "gh"}]})
            return _FakeResponse({})

        client = EasyCloudClient(
            base_url="http://127.0.0.1:8090",
            config_path=self.config_path,
            urlopen_fn=fake_urlopen,
        )
        res = run_preflight(client)
        self.assertTrue(res["ok"])
        self.assertTrue(res.get("fallback"))

        sub = generate_random_subdomain("My App", env="test", base_domain="example.com")
        self.assertRegex(sub, r"^my-app-test-[a-z0-9]{4}\.example\.com$")

    def test_subcommand_routing_and_json_output(self) -> None:
        save_config({"url": "https://cloud.example.com", "token": "tok-secret-xyz"}, self.config_path)
        calls: list[tuple[str, str, str]] = []

        def fake_urlopen(req, timeout=15.0):
            body = req.data.decode("utf-8") if req.data else ""
            calls.append((req.get_method(), req.full_url, body))
            if "/api/apps/app-1/deploy" in req.full_url:
                return _FakeResponse({"ok": True, "status": "deployed"})
            if "/api/apps" in req.full_url and req.get_method() == "GET":
                return _FakeResponse({
                    "apps": [
                        {"id": "app-1", "name": "alpha-api", "domain": "alpha.example.com", "target_type": "k8s"},
                        {"id": "app-2", "name": "beta-web", "domain": "beta.example.com", "target_type": "vm_compose"},
                    ]
                })
            if "/api/apps/app-1/secrets" in req.full_url:
                return _FakeResponse({"ok": True, "updated": ["API_KEY"], "API_KEY": "raw-should-redact"})
            if "/api/artifacts/download" in req.full_url:
                return _FakeResponse(b"APK_BINARY_BYTES")
            if "/api/artifacts" in req.full_url:
                return _FakeResponse({"local": [{"name": "app-release.apk", "size": 1024}], "github": []})
            if "/api/users/approve" in req.full_url:
                return _FakeResponse({"ok": True, "approved": "42"})
            if "/api/users" in req.full_url and req.get_method() == "GET":
                return _FakeResponse({"users": [{"id": 42, "username": "newdev", "status": "pending", "is_active": False}]})
            if "/api/tools/gh/operations/dispatch" in req.full_url:
                return _FakeResponse({"ok": True, "operationId": "op-1"})
            if "/api/automation/workflows" in req.full_url:
                return _FakeResponse({"workflows": [{"id": "wf-1", "name": "build-apk", "namespace": "ci"}]})
            return _FakeResponse({"ok": True})

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            # 1. --json before subcommand: app list --search
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = main(["--json", "--config", str(self.config_path), "app", "list", "--search", "alp"])
            self.assertEqual(rc, 0)
            apps_out = json.loads(buf.getvalue())
            self.assertEqual(len(apps_out["apps"]), 1)
            self.assertEqual(apps_out["apps"][0]["name"], "alpha-api")

            # 2. deploy with --random-domain and --dry-run
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = main([
                    "--config", str(self.config_path),
                    "deploy", "app-1", "--env", "prod", "--random-domain", "--dry-run", "--json",
                ])
            self.assertEqual(rc, 0)
            dep_out = json.loads(buf.getvalue())
            self.assertRegex(dep_out["domain"], r"^app-1-prod-[a-z0-9]{4}\.easycloud\.local$")

            # 3. svc scale / restart / logs / delete
            for svc_args in [
                ["svc", "status"],
                ["svc", "logs", "web", "--namespace", "apps"],
                ["svc", "restart", "web", "--namespace", "apps"],
                ["svc", "scale", "web", "--replicas", "3"],
                ["svc", "delete", "web", "--namespace", "apps"],
            ]:
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(main(["--config", str(self.config_path), "--json", *svc_args]), 0)

            # 4. action run
            with redirect_stdout(io.StringIO()):
                self.assertEqual(
                    main(["--config", str(self.config_path), "action", "run", "gh", "dispatch", "--input", '{"ref":"main"}', "--json"]),
                    0,
                )

            # 5. apk list & download
            apk_dest = self.tmp_path / "out.apk"
            with redirect_stdout(io.StringIO()):
                self.assertEqual(main(["--config", str(self.config_path), "apk", "list", "--json"]), 0)
                self.assertEqual(
                    main(["--config", str(self.config_path), "apk", "download", "app-release.apk", "--out", str(apk_dest), "--json"]),
                    0,
                )
            self.assertEqual(apk_dest.read_bytes(), b"APK_BINARY_BYTES")

            # 6. wf list & secrets (redacted!)
            buf_sec = io.StringIO()
            with redirect_stdout(buf_sec):
                self.assertEqual(main(["--config", str(self.config_path), "wf", "list", "--json"]), 0)
                self.assertEqual(
                    main(["--config", str(self.config_path), "wf", "secrets", "--app", "app-1", "--set", "API_KEY=raw-should-redact", "--json"]),
                    0,
                )
            self.assertNotIn("raw-should-redact", buf_sec.getvalue())
            self.assertNotIn("tok-secret-xyz", buf_sec.getvalue())

            # 7. users pending / approve / reject
            with redirect_stdout(io.StringIO()):
                self.assertEqual(main(["--config", str(self.config_path), "users", "pending", "--json"]), 0)
                self.assertEqual(main(["--config", str(self.config_path), "users", "approve", "42", "--json"]), 0)
                self.assertEqual(main(["--config", str(self.config_path), "users", "reject", "42", "--json"]), 0)

            # 8. completion bash/zsh/fish
            for shell in ("bash", "zsh", "fish"):
                buf_comp = io.StringIO()
                with redirect_stdout(buf_comp):
                    self.assertEqual(main(["completion", shell]), 0)
                self.assertIn("easycloud", buf_comp.getvalue())

    def test_tui_fuzzy_search_table_fallback_and_menu(self) -> None:
        items = [
            {"name": "easycloud-api", "repo": "org/api"},
            {"name": "mobile-wallet", "repo": "org/wallet"},
        ]
        matched = fuzzy_filter("mwl", items)
        self.assertEqual(matched[0]["name"], "mobile-wallet")

        # Test both Rich and stdlib ANSI fallback rendering
        rich_tbl = render_table("Apps", ["Name", "Status"], [["api", "ok"]], use_rich=True)
        stdlib_tbl = render_table("Apps", ["Name", "Status"], [["api", "ok"]], use_rich=False)
        self.assertIn("Apps", rich_tbl)
        self.assertIn("Apps", stdlib_tbl)
        self.assertIn("api", stdlib_tbl)

        def fake_urlopen(req, timeout=15.0):
            if "/api/apps" in req.full_url:
                return _FakeResponse({"apps": [{"id": "1", "name": "demo", "target_type": "k8s", "domain": "demo.local"}]})
            return _FakeResponse({})

        client = EasyCloudClient(
            base_url="http://127.0.0.1:8090",
            config_path=self.config_path,
            urlopen_fn=fake_urlopen,
        )
        inputs = iter(["1", "dem", "0"])
        outputs: list[str] = []
        rc = run_interactive_menu(
            client,
            input_fn=lambda _prompt: next(inputs),
            output_fn=outputs.append,
            use_rich=False,
        )
        self.assertEqual(rc, 0)
        joined = "\n".join(outputs)
        self.assertIn("EasyCloud CLI", joined)
        self.assertIn("demo", joined)


if __name__ == "__main__":
    unittest.main()
