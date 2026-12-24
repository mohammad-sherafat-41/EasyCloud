import os
import tempfile
import unittest
from pathlib import Path

class ToolRegistryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["SERVICE_MODULES_DB_PATH"] = str(Path(self.tmp.name) / "services.sqlite3")
        from service_modules import store
        self.previous_db_path = store.DB_PATH
        store.DB_PATH = Path(os.environ["SERVICE_MODULES_DB_PATH"])
        from integration_platform import registry
        registry.initialize()
        self.registry = registry

    def tearDown(self):
        from service_modules import store
        store.DB_PATH = self.previous_db_path
        self.tmp.cleanup()

    def manifest(self):
        return {
            "schemaVersion": "1.0",
            "id": "github-actions",
            "name": "GitHub Actions",
            "category": "ci-cd",
            "integrationMode": "api",
            "adapter": {"id": "github", "version": "1.0"},
            "capabilities": [
                {"id": "workflows.list", "operation": "read", "permission": "workflows.read",
                 "inputSchema": {"type": "object"}}
            ]
        }

    def test_register_get_and_capabilities(self):
        item = self.registry.register(self.manifest())
        self.assertEqual(item["id"], "github-actions")
        self.assertEqual(self.registry.list_capabilities("github-actions")[0]["id"], "workflows.list")

    def test_upsert_preserves_lifecycle_state(self):
        self.registry.register(self.manifest())
        self.registry.set_state("github-actions", "healthy")
        manifest = self.manifest()
        manifest["name"] = "GitHub Actions Provider"
        item = self.registry.register(manifest)
        self.assertEqual(item["lifecycle_state"], "healthy")
        self.assertEqual(item["name"], "GitHub Actions Provider")

    def test_reject_duplicate_capability_and_invalid_endpoint(self):
        manifest = self.manifest()
        manifest["capabilities"].append(dict(manifest["capabilities"][0]))
        with self.assertRaises(self.registry.ManifestError):
            self.registry.register(manifest)
        manifest = self.manifest()
        manifest["endpoints"] = {"api": "file:///etc/passwd"}
        with self.assertRaises(self.registry.ManifestError):
            self.registry.register(manifest)

    def test_remove_only_registry_record(self):
        self.registry.register(self.manifest())
        self.assertTrue(self.registry.remove("github-actions"))
        self.assertIsNone(self.registry.get("github-actions"))

if __name__ == "__main__":
    unittest.main()
