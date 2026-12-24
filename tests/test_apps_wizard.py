"""Unit tests for the EasyCloud Create & Deploy App wizard modules."""
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from service_modules import apps, deploy_targets, store  # noqa: E402
from service_modules.minicloud_workflows import MiniCloudWorkflowStore  # noqa: E402


class AppsWizardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.orig_db = store.DB_PATH
        store.DB_PATH = Path(self.tmp.name) / "service_modules.sqlite3"
        apps.initialize()

    def tearDown(self):
        store.DB_PATH = self.orig_db
        self.tmp.cleanup()

    def test_git_app_default_root_and_subfolder(self):
        a1 = apps.create_app(
            name="kids-api",
            source_type="git",
            source_config={"repo": "example-org/sample-android-app"},
            target_type="vm_compose",
            domain="api.example.ir",
            runtime_config={"port": 3000, "replicas": 1, "env": {"NODE_ENV": "production"}},
            workflows=[{"file": "api-node-deploy.yml", "branch": "main", "folder": "apps/api"}],
        )
        self.assertEqual(a1["source_config"]["subfolder"], ".")
        self.assertEqual(a1["domain"], "api.example.ir")

        a2 = apps.create_app(
            name="kids-admin",
            source_type="git",
            source_config={
                "repo": "example-org/sample-monorepo",
                "subfolder": "/apps/admin/",
            },
            target_type="k8s",
            target_config={"namespace": "kids", "storage_size": "2Gi"},
        )
        self.assertEqual(a2["source_config"]["subfolder"], "apps/admin")
        self.assertEqual(len(apps.list_apps()), 2)

    def test_validation_blocks_traversal_and_secret_env_leakage(self):
        with self.assertRaises(ValueError):
            apps.create_app(
                name="bad-sub",
                source_type="git",
                source_config={"repo": "org/repo", "subfolder": "../etc"},
                target_type="vm_compose",
            )
        with self.assertRaises(ValueError):
            apps.create_app(
                name="bad-env",
                source_type="docker_image",
                source_config={"image": "nginx", "tag": "alpine"},
                target_type="k8s",
                runtime_config={"port": 80, "env": {"DB_PASSWORD": "leak"}},
            )

    def test_k8s_dry_run_manifests_with_storage_and_ingress(self):
        app = apps.create_app(
            name="web-portal",
            source_type="docker_image",
            source_config={"image": "ghcr.io/mohammad-sherafat-41/web", "tag": "v1.2.0"},
            domain="portal.example.com",
            runtime_config={"port": 8080, "replicas": 2},
            target_type="k8s",
            target_config={"namespace": "prod", "storage_size": "5Gi", "mount_path": "/app/data"},
        )
        res = deploy_targets.deploy_app(app["id"], dry_run=True)
        self.assertTrue(res["dry_run"])
        kinds = [m["kind"] for m in res["manifests"]]
        self.assertEqual(kinds, ["Namespace", "PersistentVolumeClaim", "Deployment", "Service", "Ingress"])
        dep = [m for m in res["manifests"] if m["kind"] == "Deployment"][0]
        c = dep["spec"]["template"]["spec"]["containers"][0]
        self.assertIn("limits", c["resources"])
        self.assertFalse(c["securityContext"]["allowPrivilegeEscalation"])

    def test_workflows_and_secrets_saved_separately_in_minicloud(self):
        app = apps.create_app(
            name="finance-app",
            source_type="git",
            source_config={"repo": "example-org/sample-monorepo", "subfolder": "apps/api"},
            target_type="vm_compose",
            workflows=[{"file": "api-node-deploy.yml", "branch": "main", "folder": "apps/api"}],
        )
        wf_store = MiniCloudWorkflowStore(Path(self.tmp.name) / "mc-storage")
        out = deploy_targets.attach_app_workflows_and_secrets(
            app,
            workflow_store=wf_store,
            templates_dir=ROOT / "workflow-templates",
            secrets_map={"DEPLOY_KEY": "secret-val-123"},
        )
        self.assertEqual(out["saved_secret_keys"], ["DEPLOY_KEY"])
        self.assertTrue((wf_store.workflows_dir / "api-node-deploy.yml").is_file())
        sf = wf_store._secrets_file("example-org/sample-monorepo")
        self.assertEqual(oct(stat.S_IMODE(sf.stat().st_mode)), "0o600")
        self.assertNotIn("secret-val-123", json.dumps(apps.get_app(app["id"])))

    def test_cached_repo_fallback(self):
        cache = Path(self.tmp.name) / "repos-cache.json"
        cache.write_text(json.dumps([{"repo": "mohammad-sherafat-41/EasyCloud"}]), encoding="utf-8")
        res = deploy_targets.fetch_github_repos_with_fallback(None, cache)
        self.assertEqual(res["source"], "cache")
        self.assertEqual(res["repos"], ["mohammad-sherafat-41/EasyCloud"])


if __name__ == "__main__":
    unittest.main()
