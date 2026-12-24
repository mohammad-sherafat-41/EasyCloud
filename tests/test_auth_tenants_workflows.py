"""Unit tests for pending user approval, multi-tenant auth_db, and Mini Cloud workflow storage."""
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "dashboard"))

import auth_db  # noqa: E402
from service_modules.minicloud_workflows import MiniCloudWorkflowStore  # noqa: E402


class AuthPendingAndTenantsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.orig_db = auth_db.DB_PATH
        auth_db.DB_PATH = Path(self.tmp.name) / "dashboard.sqlite3"
        os.environ["DASHBOARD_ADMIN_USERNAME"] = "admin"
        os.environ["DASHBOARD_ADMIN_PASSWORD"] = "StrongAdminPass!123"
        auth_db.initialize()

    def tearDown(self):
        auth_db.DB_PATH = self.orig_db
        os.environ.pop("DASHBOARD_ADMIN_USERNAME", None)
        os.environ.pop("DASHBOARD_ADMIN_PASSWORD", None)
        self.tmp.cleanup()

    def test_pending_registration_requires_email_and_mobile(self):
        with self.assertRaises(ValueError):
            auth_db.register_pending_user("alice", "", "09123456789", "StrongPass!1234")
        with self.assertRaises(ValueError):
            auth_db.register_pending_user("alice", "alice@example.com", "123", "StrongPass!1234")

    def test_pending_user_cannot_login_until_approved(self):
        user = auth_db.register_pending_user(
            "bob", "bob@example.com", "09123456789", "StrongPass!1234", "Bob Test"
        )
        self.assertEqual(user["status"], "pending")
        self.assertFalse(user["is_active"])
        self.assertEqual(user["email"], "bob@example.com")
        self.assertEqual(user["mobile"], "09123456789")
        self.assertIsNone(auth_db.create_session("bob", "StrongPass!1234"))

        approved = auth_db.approve_user(user["id"], action="approve", role="operator")
        self.assertTrue(approved)
        sess = auth_db.create_session("bob", "StrongPass!1234")
        self.assertIsNotNone(sess)
        self.assertEqual(sess[1]["role"], "operator")
        self.assertEqual(sess[1]["status"], "active")

        auth_db.approve_user(user["id"], action="reject")
        self.assertIsNone(auth_db.get_session(sess[0]))

    def test_tenants_crud_and_user_assignment(self):
        tenants = auth_db.list_tenants()
        self.assertEqual(len(tenants), 1)
        self.assertEqual(tenants[0]["slug"], "default")
        self.assertIn("admin", tenants[0]["users"])

        t = auth_db.create_tenant("Kids Platform", "kids-platform")
        auth_db.assign_user_tenant("admin", t["id"], action="add")
        updated = [x for x in auth_db.list_tenants() if x["id"] == t["id"]][0]
        self.assertIn("admin", updated["users"])

        auth_db.assign_user_tenant("admin", t["id"], action="remove")
        updated = [x for x in auth_db.list_tenants() if x["id"] == t["id"]][0]
        self.assertNotIn("admin", updated["users"])

        with self.assertRaises(ValueError):
            auth_db.delete_tenant(1)
        self.assertTrue(auth_db.delete_tenant(t["id"]))


class MiniCloudWorkflowStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = MiniCloudWorkflowStore(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_workflows_configs_and_secrets_are_stored_separately(self):
        wf_path = self.store.save_workflow("deploy-api.yml", "name: Deploy API\non:\n  workflow_dispatch:\n")
        self.assertTrue(wf_path.is_file())
        self.assertIn("workflows", wf_path.parts)

        repo = "mohammad-sherafat-41/EasyCloud"
        cfg = self.store.set_repo_workflow_config(
            repo, "deploy-api.yml", branch="main", folder="apps/api", runner="self-hosted", enabled=True
        )
        self.assertEqual(cfg["folder"], "apps/api")
        self.assertEqual(self.store.get_repo_configs(repo)["deploy-api.yml"]["branch"], "main")

        sf = self.store.set_repo_secret(repo, "DEPLOY_TOKEN", "super-secret-value")
        self.assertEqual(oct(stat.S_IMODE(sf.stat().st_mode)), "0o600")

        meta = self.store.list_repo_secret_meta(repo)
        self.assertEqual(meta[0]["key"], "DEPLOY_TOKEN")
        self.assertTrue(meta[0]["set"])
        self.assertNotIn("super-secret-value", str(meta))

        self.assertTrue(self.store.delete_repo_secret(repo, "DEPLOY_TOKEN"))
        self.assertTrue(self.store.detach_repo_workflow(repo, "deploy-api.yml"))
        self.assertTrue(self.store.delete_workflow("deploy-api.yml"))


if __name__ == "__main__":
    unittest.main()
