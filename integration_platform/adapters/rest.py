"""REST/OpenAPI adapter with per-tool operation allowlists and outbound SSRF enforcement."""
import json
import time
from typing import Any, Callable
from urllib.parse import urlencode, urlparse

from integration_platform.security.outbound import OutboundPolicyError, safe_http_request
from integration_platform.security.redaction import redact_secrets

from .base import (
    AdapterError,
    HealthResult,
    OperationContext,
    OperationResult,
    PaginationInfo,
    ToolAdapter,
    ValidationResult,
)

HTTP_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE"}


class RestOpenApiAdapter(ToolAdapter):
    """Config-driven REST adapter enforcing explicit operation allowlists and host allowlists."""

    adapter_id = "rest-openapi"
    version = "1.0.0"
    supported_transports = ("rest", "openapi")

    def __init__(
        self,
        *,
        base_url: str = "",
        allowed_hosts: tuple[str, ...] = (),
        allowed_operations: dict[str, dict[str, Any]] | None = None,
        health_path: str = "/health",
        allow_private: bool = False,
        allow_loopback: bool = False,
        resolver: Callable[[str, int], list[str]] | None = None,
        credential_resolver: Callable[[str | None], dict[str, str]] | None = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.allowed_hosts = allowed_hosts
        self.allowed_operations = allowed_operations or {}
        self.health_path = health_path
        self.allow_private = allow_private
        self.allow_loopback = allow_loopback
        self.resolver = resolver
        self.credential_resolver = credential_resolver

    def validate_config(self, config: dict[str, Any]) -> ValidationResult:
        errors: list[str] = []
        base_url = config.get("base_url") or self.base_url
        if not isinstance(base_url, str) or not base_url.startswith(("http://", "https://")):
            errors.append("base_url must be an absolute http(s) URL")
        else:
            parsed = urlparse(base_url)
            if not parsed.hostname:
                errors.append("base_url must include a hostname")
            if parsed.username or parsed.password:
                errors.append("base_url must not embed credentials")

        ops = config.get("allowed_operations", self.allowed_operations)
        if not isinstance(ops, dict):
            errors.append("allowed_operations must be a mapping")
        else:
            for op_name, spec in ops.items():
                if not isinstance(spec, dict):
                    errors.append(f"Operation '{op_name}' spec must be an object")
                    continue
                method = str(spec.get("method", "GET")).upper()
                path = spec.get("path", "")
                if method not in HTTP_METHODS:
                    errors.append(f"Operation '{op_name}' has unsupported HTTP method '{method}'")
                if not isinstance(path, str) or not path.startswith("/"):
                    errors.append(f"Operation '{op_name}' path must start with '/'")
        return ValidationResult(valid=len(errors) == 0, errors=errors)

    def discover_capabilities(self, ctx: OperationContext) -> list[dict[str, Any]]:
        ctx.check_cancelled()
        caps = []
        for op_name, spec in self.allowed_operations.items():
            method = str(spec.get("method", "GET")).upper()
            op_class = spec.get("operation") or ("read" if method == "GET" else "write")
            caps.append({
                "id": op_name,
                "operation": op_class,
                "permission": spec.get("permission", f"tools.{op_class}"),
                "inputSchema": spec.get("inputSchema", {"type": "object"}),
            })
        return caps

    def _effective_allowed_hosts(self, ctx: OperationContext) -> tuple[str, ...]:
        if ctx.allowed_hosts:
            return ctx.allowed_hosts
        if self.allowed_hosts:
            return self.allowed_hosts
        hostname = urlparse(self.base_url).hostname
        return (hostname,) if hostname else ()

    def _auth_headers(self, ctx: OperationContext) -> dict[str, str]:
        if self.credential_resolver:
            return dict(self.credential_resolver(ctx.credential_ref) or {})
        return {}

    def health_check(self, ctx: OperationContext) -> HealthResult:
        ctx.check_cancelled()
        start = time.monotonic()
        url = self.base_url + self.health_path
        try:
            status, _headers, _raw = safe_http_request(
                url,
                method="GET",
                headers=self._auth_headers(ctx),
                allowed_hosts=self._effective_allowed_hosts(ctx),
                allow_private=self.allow_private,
                allow_loopback=self.allow_loopback,
                resolver=self.resolver,
                timeout_seconds=ctx.timeout_seconds,
            )
            latency_ms = round((time.monotonic() - start) * 1000.0, 2)
            if 200 <= status < 300:
                return HealthResult(status="healthy", message="OK", latency_ms=latency_ms, provider_meta={"http_status": status})
            return HealthResult(status="degraded", message=f"HTTP {status}", latency_ms=latency_ms, provider_meta={"http_status": status})
        except OutboundPolicyError as exc:
            raise AdapterError(exc.code, str(exc)) from exc
        except TimeoutError as exc:
            raise AdapterError("TIMEOUT", str(exc), retryable=True) from exc
        except Exception as exc:
            return HealthResult(status="unavailable", message=redact_secrets(str(exc)))

    def execute(self, operation: str, payload: dict[str, Any], ctx: OperationContext) -> OperationResult:
        ctx.check_cancelled()
        if operation not in self.allowed_operations:
            raise AdapterError("UNSUPPORTED_OPERATION", f"Operation '{operation}' is not in the tool allowlist")

        spec = self.allowed_operations[operation]
        method = str(spec.get("method", "GET")).upper()
        path = spec["path"]
        url = self.base_url + path

        query_params = dict(payload.get("query") or {}) if isinstance(payload, dict) else {}
        if isinstance(payload, dict) and payload.get("cursor"):
            query_params["cursor"] = payload["cursor"]
        if query_params:
            url = f"{url}?{urlencode(query_params)}"

        body_bytes = None
        headers = {"Accept": "application/json", **self._auth_headers(ctx)}
        if method in {"POST", "PUT", "PATCH"}:
            body_data = payload.get("body", payload) if isinstance(payload, dict) else payload
            body_bytes = json.dumps(body_data).encode("utf-8")
            headers["Content-Type"] = "application/json"

        try:
            status, resp_headers, raw = safe_http_request(
                url,
                method=method,
                headers=headers,
                body=body_bytes,
                allowed_hosts=self._effective_allowed_hosts(ctx),
                allow_private=self.allow_private,
                allow_loopback=self.allow_loopback,
                resolver=self.resolver,
                timeout_seconds=ctx.timeout_seconds,
            )
        except OutboundPolicyError as exc:
            raise AdapterError(exc.code, str(exc)) from exc
        except TimeoutError as exc:
            raise AdapterError("TIMEOUT", "Upstream request timed out", retryable=True) from exc
        except Exception as exc:
            raise AdapterError("UPSTREAM_ERROR", f"Upstream request failed: {exc}", retryable=True) from exc

        ctx.check_cancelled()
        decoded_text = raw.decode("utf-8", errors="replace")
        try:
            parsed = json.loads(decoded_text) if decoded_text else {}
        except ValueError:
            parsed = {"text": decoded_text}

        if status == 401:
            raise AdapterError("UNAUTHORIZED", "Upstream rejected credentials", safe_details={"http_status": status})
        if status == 403:
            raise AdapterError("FORBIDDEN", "Upstream denied access", safe_details={"http_status": status})
        if status == 404:
            raise AdapterError("NOT_FOUND", "Upstream resource not found", safe_details={"http_status": status})
        if status == 429:
            raise AdapterError("RATE_LIMITED", "Upstream rate limit exceeded", safe_details={"http_status": status}, retryable=True)
        if status >= 400:
            raise AdapterError("UPSTREAM_ERROR", f"Upstream returned HTTP {status}", safe_details={"http_status": status, "body": parsed}, retryable=status >= 500)

        pagination = None
        if isinstance(parsed, dict) and ("next_cursor" in parsed or "has_more" in parsed):
            pagination = PaginationInfo(
                next_cursor=parsed.get("next_cursor"),
                has_more=bool(parsed.get("has_more", False)),
                total=parsed.get("total"),
            )

        return OperationResult(
            ok=True,
            data=parsed,
            pagination=pagination,
            provider_meta={"http_status": status, "request_id": ctx.request_id},
            raw_response={"status": status, "headers": resp_headers, "body": parsed} if ctx.diagnostic_mode else None,
        )
