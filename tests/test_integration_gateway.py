import os
import tempfile
import time
import unittest
from pathlib import Path

from integration_platform.security.redaction import REDACTED


class IntegrationGatewayTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["SERVICE_MODULES_DB_PATH"] = str(Path(self.tmp.name) / "services.sqlite3")
        from service_modules import store
        self.previous_db_path = store.DB_PATH
        store.DB_PATH = Path(os.environ["SERVICE_MODULES_DB_PATH"])

        from integration_platform import registry as tool_registry
        from integration_platform.adapters import AdapterError, AdapterRegistry, MockToolAdapter
        from integration_platform.gateway import IntegrationGateway, SlidingWindowRateLimiter
        from integration_platform.gateway.credentials import CredentialResolver

        self.tool_registry = tool_registry
        self.AdapterError = AdapterError
        tool_registry.initialize()

        self.adapters = AdapterRegistry()
        self.mock = MockToolAdapter()
        self.adapters.register(self.mock)
        self.creds = CredentialResolver()
        self.creds.register_profile("cred:mock", headers_factory=lambda: {"Authorization": "Bearer secret-token"})
        self.gateway = IntegrationGateway(
            adapters=self.adapters,
            credentials=self.creds,
            rate_limiter=SlidingWindowRateLimiter(max_requests=5, window_seconds=60.0),
        )

        self.tool_registry.register({
            "schemaVersion": "1.0",
            "id": "mock-tool",
            "name": "Mock Tool",
            "category": "ci-cd",
            "integrationMode": "api",
            "adapter": {"id": "mock", "version": "1.0.0"},
            "credentialRef": "cred:mock",
            "capabilities": [
                {"id": "items.list", "operation": "read", "permission": "mock.read", "inputSchema": {"type": "object"}},
                {"id": "items.create", "operation": "write", "permission": "mock.write", "inputSchema": {"type": "object"}},
                {"id": "items.delete", "operation": "destructive", "permission": "mock.delete", "inputSchema": {"type": "object"}},
                {"id": "echo", "operation": "write", "permission": "mock.write", "inputSchema": {"type": "object"}},
            ],
        })

    def tearDown(self):
        from service_modules import store
        store.DB_PATH = self.previous_db_path
        self.tmp.cleanup()

    def test_rbac_project_scope_and_destructive_approval(self):
        viewer = {"username": "viewer1", "role": "viewer", "project_ids": ["proj-a"]}
        operator = {"username": "op1", "role": "operator", "project_ids": ["proj-a"]}
        admin = {"username": "admin1", "role": "admin"}

        # Viewer can read
        op = self.gateway.invoke("mock-tool", "items.list", {}, actor=viewer, project_id="proj-a")
        self.assertEqual(op["status"], "succeeded")

        # Viewer cannot write
        with self.assertRaises(self.AdapterError) as cm_write:
            self.gateway.invoke("mock-tool", "items.create", {}, actor=viewer, project_id="proj-a")
        self.assertEqual(cm_write.exception.code, "FORBIDDEN")

        # Operator cannot access unapproved project
        with self.assertRaises(self.AdapterError) as cm_proj:
            self.gateway.invoke("mock-tool", "items.create", {}, actor=operator, project_id="proj-b")
        self.assertEqual(cm_proj.exception.code, "FORBIDDEN")

        # Destructive operation requires explicit approval even for admin
        with self.assertRaises(self.AdapterError) as cm_destr:
            self.gateway.invoke("mock-tool", "items.delete", {}, actor=admin, approval_granted=False)
        self.assertEqual(cm_destr.exception.code, "FORBIDDEN")

        op_del = self.gateway.invoke("mock-tool", "items.delete", {}, actor=admin, approval_granted=True)
        self.assertEqual(op_del["status"], "succeeded")

    def test_idempotency_and_secret_redaction_in_audit(self):
        admin = {"username": "admin1", "role": "admin"}
        op1 = self.gateway.invoke(
            "mock-tool",
            "items.create",
            {"name": "svc", "api_token": "super-secret-value"},
            actor=admin,
            idempotency_key="idem-1",
        )
        op2 = self.gateway.invoke(
            "mock-tool",
            "items.create",
            {"name": "svc", "api_token": "super-secret-value"},
            actor=admin,
            idempotency_key="idem-1",
        )
        self.assertEqual(op1["id"], op2["id"])
        self.assertEqual(op1["input"]["api_token"], REDACTED)

        audit_rows = self.gateway.list_audit(actor=admin, tool_id="mock-tool")
        self.assertTrue(len(audit_rows) >= 1)
        self.assertNotIn("super-secret-value", str(audit_rows))

    def test_rate_limiting(self):
        admin = {"username": "rate-user", "role": "admin"}
        for _ in range(5):
            self.gateway.invoke("mock-tool", "items.list", {}, actor=admin)
        with self.assertRaises(self.AdapterError) as cm:
            self.gateway.invoke("mock-tool", "items.list", {}, actor=admin)
        self.assertEqual(cm.exception.code, "RATE_LIMITED")

    def test_async_operation_and_cancellation(self):
        admin = {"username": "async-user", "role": "admin"}
        op = self.gateway.invoke(
            "mock-tool",
            "echo",
            {"sleep_seconds": 0.5},
            actor=admin,
            async_mode=True,
        )
        self.assertIn(op["status"], {"queued", "running"})
        cancelled = self.gateway.cancel_operation(op["id"], actor=admin)
        self.assertEqual(cancelled["status"], "cancelled")
        time.sleep(0.08)
        fetched = self.gateway.get_operation(op["id"], actor=admin)
        self.assertEqual(fetched["status"], "cancelled")

    def test_connection_test_updates_tool_state(self):
        admin = {"username": "admin1", "role": "admin"}
        health = self.gateway.test_connection("mock-tool", actor=admin)
        self.assertEqual(health["status"], "healthy")
        tool = self.tool_registry.get("mock-tool")
        self.assertEqual(tool["lifecycle_state"], "healthy")

    def test_credential_expiry_rejected(self):
        self.creds.register_profile(
            "cred:expired",
            headers_factory=lambda: {"Authorization": "Bearer old"},
            expires_at=int(time.time()) - 10,
        )
        with self.assertRaises(self.AdapterError) as cm:
            self.creds.resolve_headers("cred:expired")
        self.assertEqual(cm.exception.code, "UNAUTHORIZED")


if __name__ == "__main__":
    unittest.main()
