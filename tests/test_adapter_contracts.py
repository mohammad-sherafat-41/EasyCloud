import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from integration_platform.adapters import (
    ADAPTER_ERROR_CODES,
    AdapterError,
    AdapterRegistry,
    MockToolAdapter,
    OperationContext,
    RestOpenApiAdapter,
)
from integration_platform.security.outbound import OutboundPolicyError, safe_http_request, validate_outbound_url
from integration_platform.security.redaction import REDACTED, redact_secrets


class _FixtureHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/health":
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"status":"ok"}')
            return
        if self.path.startswith("/items"):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({
                "items": [{"id": "1"}],
                "next_cursor": "2",
                "has_more": True,
                "api_token": "fixture-secret-token",
            }).encode())
            return
        if self.path == "/redirect-evil":
            self.send_response(302)
            self.send_header("Location", "http://169.254.169.254/latest/meta-data/")
            self.end_headers()
            return
        self.send_response(404)
        self.end_headers()

    def log_message(self, *args):
        pass


class AdapterContractTests(unittest.TestCase):
    def setUp(self):
        self.registry = AdapterRegistry()
        self.mock = MockToolAdapter()
        self.registry.register(self.mock)

    def _ctx(self, **overrides):
        defaults = {
            "request_id": "req-123",
            "actor_id": "user-1",
            "actor_role": "operator",
            "project_id": "proj-1",
            "credential_ref": "cred:1",
            "timeout_seconds": 1.0,
        }
        defaults.update(overrides)
        return OperationContext(**defaults)

    def test_adapter_registration_and_version_compatibility(self):
        adapter = self.registry.get("mock", required_version="1.0.0")
        self.assertIs(adapter, self.mock)
        with self.assertRaises(AdapterError) as cm:
            self.registry.get("mock", required_version="2.0.0")
        self.assertEqual(cm.exception.code, "VALIDATION_ERROR")

    def test_validation_and_context_propagation(self):
        self.assertTrue(self.mock.validate_config({}).valid)
        bad = self.mock.validate_config({"fail_validation": True})
        self.assertFalse(bad.valid)
        self.assertTrue(bad.errors)

        ctx = self._ctx()
        res = self.mock.execute("items.create", {"name": "svc"}, ctx)
        self.assertTrue(res.ok)
        self.assertEqual(self.mock.calls[-1]["actor_id"], "user-1")
        self.assertEqual(self.mock.calls[-1]["request_id"], "req-123")
        self.assertEqual(self.mock.calls[-1]["credential_ref"], "cred:1")

    def test_pagination_and_diagnostic_redaction(self):
        ctx = self._ctx(diagnostic_mode=True)
        page1 = self.mock.execute("items.list", {"limit": 2}, ctx)
        self.assertTrue(page1.pagination.has_more)
        self.assertEqual(page1.pagination.next_cursor, "2")
        serialized = page1.to_dict(diagnostic_mode=True)
        self.assertIn("raw_response", serialized)
        self.assertEqual(serialized["raw_response"]["secret_token"], REDACTED)

        non_diag = page1.to_dict(diagnostic_mode=False)
        self.assertNotIn("raw_response", non_diag)

    def test_timeout_and_cancellation(self):
        with self.assertRaises(AdapterError) as cm_timeout:
            self.mock.execute("echo", {"sleep_seconds": 2.0}, self._ctx(timeout_seconds=0.1))
        self.assertEqual(cm_timeout.exception.code, "TIMEOUT")

        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(AdapterError) as cm_cancel:
            self.mock.execute("echo", {}, self._ctx(cancel_event=cancel))
        self.assertEqual(cm_cancel.exception.code, "CANCELLED")

    def test_error_normalization_and_redaction(self):
        with self.assertRaises(AdapterError) as cm:
            self.mock.execute("echo", {"force_error": "RATE_LIMITED"}, self._ctx())
        self.assertIn(cm.exception.code, ADAPTER_ERROR_CODES)
        err_dict = cm.exception.to_dict()
        self.assertEqual(err_dict["details"]["token"], REDACTED)

        redacted = redact_secrets({
            "Authorization": "Bearer abcdefgh123456",
            "nested": {"private_key": "-----BEGIN RSA PRIVATE KEY-----\nABC\n-----END RSA PRIVATE KEY-----"},
            "custom": {"pin": "9999"},
        }, sensitive_paths={"custom.pin"})
        self.assertEqual(redacted["Authorization"], REDACTED)
        self.assertEqual(redacted["nested"]["private_key"], REDACTED)
        self.assertEqual(redacted["custom"]["pin"], REDACTED)

    def test_ssrf_and_dns_rebinding_blocked_by_default(self):
        for url in [
            "http://127.0.0.1:8090/api",
            "http://localhost/api",
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.5/internal",
            "file:///etc/passwd",
        ]:
            with self.assertRaises(OutboundPolicyError):
                validate_outbound_url(url)

        # Simulated DNS rebinding: public-looking hostname resolving to private IP
        with self.assertRaises(OutboundPolicyError):
            validate_outbound_url(
                "https://api.example.com/v1",
                allowed_hosts={"api.example.com"},
                resolver=lambda host, port: ["192.168.1.10"],
            )

    def test_rest_adapter_against_fixture_server_and_redirect_block(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), _FixtureHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            adapter = RestOpenApiAdapter(
                base_url=f"http://127.0.0.1:{port}",
                allowed_hosts=("127.0.0.1",),
                allowed_operations={
                    "items.list": {"method": "GET", "path": "/items", "operation": "read"},
                },
                allow_loopback=True,
                credential_resolver=lambda ref: {"Authorization": "Bearer top-secret-token-123"},
            )
            self.assertTrue(adapter.validate_config({}).valid)
            health = adapter.health_check(self._ctx())
            self.assertEqual(health.status, "healthy")

            res = adapter.execute("items.list", {}, self._ctx())
            self.assertTrue(res.ok)
            self.assertTrue(res.pagination.has_more)
            self.assertEqual(res.to_dict()["data"]["api_token"], REDACTED)

            with self.assertRaises(AdapterError) as cm_op:
                adapter.execute("items.unlisted", {}, self._ctx())
            self.assertEqual(cm_op.exception.code, "UNSUPPORTED_OPERATION")

            # Redirect to link-local metadata IP must be blocked
            with self.assertRaises(OutboundPolicyError):
                safe_http_request(
                    f"http://127.0.0.1:{port}/redirect-evil",
                    allowed_hosts=("127.0.0.1", "169.254.169.254"),
                    allow_loopback=True,
                )
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
