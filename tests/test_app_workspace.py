"""Unit tests for App-Centric Workspace helpers (random subdomains & k8s status)."""
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from service_modules import app_workspace  # noqa: E402


class AppWorkspaceTests(unittest.TestCase):
    def test_random_subdomain_format(self):
        dom = app_workspace.generate_random_subdomain("Kids API", "test")
        self.assertRegex(dom, r"^kids-api-test-[a-z0-9]{4}\.example\.com$")
        dom2 = app_workspace.generate_random_subdomain("Kids API", "prod")
        self.assertNotEqual(dom, dom2)

    def test_parse_k8s_app_status_filters_system_and_joins_metrics(self):
        pods = {
            "items": [
                {
                    "metadata": {"name": "coredns-123", "namespace": "kube-system"},
                    "status": {"phase": "Running"},
                },
                {
                    "metadata": {"name": "kids-api-abc-xyz", "namespace": "test", "labels": {"app": "kids-api"}},
                    "status": {
                        "phase": "Running",
                        "containerStatuses": [{"ready": True, "restartCount": 1}],
                    },
                },
            ]
        }
        ing = {
            "items": [
                {
                    "metadata": {"name": "kids-api", "namespace": "test"},
                    "spec": {"rules": [{"host": "kids-api-test-ab12.example.com"}]},
                }
            ]
        }
        pvc = {
            "items": [
                {
                    "metadata": {"name": "kids-api-data", "namespace": "test"},
                    "spec": {"resources": {"requests": {"storage": "2Gi"}}},
                }
            ]
        }
        top_txt = "kids-api-abc-xyz 12m 64Mi\n"
        rows = app_workspace.parse_k8s_app_status(pods, {}, ing, pvc, top_txt)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["app"], "kids-api")
        self.assertEqual(rows[0]["namespace"], "test")
        self.assertEqual(rows[0]["cpu"], "12m")
        self.assertEqual(rows[0]["memory"], "64Mi")
        self.assertEqual(rows[0]["pvc"], "2Gi")
        self.assertEqual(rows[0]["domain"], "kids-api-test-ab12.example.com")
        self.assertEqual(rows[0]["restarts"], 1)

    def test_control_validation_blocks_bad_names(self):
        with self.assertRaises(ValueError):
            app_workspace.control_k8s_service("bad name!", "test", "restart")
        with self.assertRaises(ValueError):
            app_workspace.control_k8s_service("kids-api", "test", "unknown-act")


if __name__ == "__main__":
    unittest.main()
