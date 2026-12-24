"""Outbound HTTP request policy, SSRF protection, and redirect revalidation."""
import ipaddress
import socket
import time
import urllib.error
import urllib.request
from typing import Callable
from urllib.parse import urljoin, urlparse


class OutboundPolicyError(ValueError):
    """Raised when an outbound URL or redirect target violates security policy."""

    def __init__(self, message: str, code: str = "DESTINATION_BLOCKED"):
        super().__init__(message)
        self.code = code


def _default_resolver(hostname: str, port: int) -> list[str]:
    infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    ips = []
    for info in infos:
        addr = info[4][0]
        # Strip IPv6 zone index if present
        ips.append(addr.split("%", 1)[0])
    return ips


def _is_forbidden_ip(ip_str: str, allow_private: bool = False, allow_loopback: bool = False) -> bool:
    ip = ipaddress.ip_address(ip_str)
    if ip.is_loopback:
        return not allow_loopback
    if ip.is_link_local or ip.is_unspecified or ip.is_multicast:
        return True
    if not allow_private and (ip.is_private or ip.is_reserved):
        return True
    return False


def validate_outbound_url(
    url: str,
    *,
    allowed_hosts: tuple[str, ...] | list[str] | set[str] | None = None,
    allow_private: bool = False,
    allow_loopback: bool = False,
    resolver: Callable[[str, int], list[str]] | None = None,
) -> str:
    """Validate scheme, host allowlist, and resolved IP addresses (anti-SSRF)."""
    if not isinstance(url, str) or not url.strip():
        raise OutboundPolicyError("URL must be a non-empty string", code="VALIDATION_ERROR")

    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        raise OutboundPolicyError(f"Unsupported URL scheme: {parsed.scheme}", code="DESTINATION_BLOCKED")
    if not parsed.hostname:
        raise OutboundPolicyError("URL must include a hostname", code="VALIDATION_ERROR")
    if parsed.username or parsed.password:
        raise OutboundPolicyError("Embedded credentials in URL are not allowed", code="VALIDATION_ERROR")

    hostname = parsed.hostname.lower()
    if allowed_hosts is not None:
        normalized_allowlist = {h.lower() for h in allowed_hosts if h}
        if hostname not in normalized_allowlist:
            raise OutboundPolicyError(f"Host '{hostname}' is not in allowed_hosts", code="DESTINATION_BLOCKED")

    port = parsed.port or (443 if parsed.scheme == "https" else 80)

    # Check literal IP directly first
    try:
        ipaddress.ip_address(hostname)
        resolved_ips = [hostname]
    except ValueError:
        resolve_fn = resolver or _default_resolver
        try:
            resolved_ips = resolve_fn(hostname, port)
        except OSError as exc:
            raise OutboundPolicyError(f"DNS resolution failed for '{hostname}': {exc}", code="DESTINATION_BLOCKED") from exc

    if not resolved_ips:
        raise OutboundPolicyError(f"No IP addresses resolved for '{hostname}'", code="DESTINATION_BLOCKED")

    for ip_str in resolved_ips:
        if _is_forbidden_ip(ip_str, allow_private=allow_private, allow_loopback=allow_loopback):
            raise OutboundPolicyError(
                f"Blocked outbound destination '{hostname}' resolving to restricted IP '{ip_str}'",
                code="DESTINATION_BLOCKED",
            )

    return url


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def safe_http_request(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
    allowed_hosts: tuple[str, ...] | list[str] | set[str] | None = None,
    allow_private: bool = False,
    allow_loopback: bool = False,
    resolver: Callable[[str, int], list[str]] | None = None,
    timeout_seconds: float = 15.0,
    max_request_bytes: int = 1024 * 1024,
    max_response_bytes: int = 2 * 1024 * 1024,
    max_redirects: int = 3,
) -> tuple[int, dict[str, str], bytes]:
    """Perform an HTTP request with SSRF checks, redirect revalidation, size limits, and overall timeout."""
    if body is not None and len(body) > max_request_bytes:
        raise OutboundPolicyError(f"Request body exceeds {max_request_bytes} bytes", code="VALIDATION_ERROR")

    deadline = time.monotonic() + max(0.1, timeout_seconds)
    current_url = url
    opener = urllib.request.build_opener(_NoRedirectHandler())

    for hop in range(max_redirects + 1):
        validate_outbound_url(
            current_url,
            allowed_hosts=allowed_hosts,
            allow_private=allow_private,
            allow_loopback=allow_loopback,
            resolver=resolver,
        )
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Overall request timeout exceeded")

        req = urllib.request.Request(
            current_url,
            data=body if hop == 0 else None,
            headers=dict(headers or {}),
            method=method if hop == 0 else "GET",
        )
        try:
            with opener.open(req, timeout=remaining) as resp:
                raw = resp.read(max_response_bytes + 1)
                if len(raw) > max_response_bytes:
                    raise OutboundPolicyError(
                        f"Response body exceeds {max_response_bytes} bytes",
                        code="UPSTREAM_ERROR",
                    )
                resp_headers = {k: v for k, v in resp.headers.items()}
                return resp.status, resp_headers, raw
        except urllib.error.HTTPError as err:
            if err.code in {301, 302, 303, 307, 308}:
                location = err.headers.get("Location") if err.headers else None
                if not location:
                    raise OutboundPolicyError("Redirect missing Location header", code="UPSTREAM_ERROR") from err
                if hop >= max_redirects:
                    raise OutboundPolicyError("Maximum redirect hops exceeded", code="DESTINATION_BLOCKED") from err
                current_url = urljoin(current_url, location)
                continue
            raw_err = err.read(max_response_bytes) if err.fp else b""
            resp_headers = {k: v for k, v in err.headers.items()} if err.headers else {}
            return err.code, resp_headers, raw_err

    raise OutboundPolicyError("Maximum redirect hops exceeded", code="DESTINATION_BLOCKED")
