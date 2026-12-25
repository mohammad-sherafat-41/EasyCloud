"""Unit tests for project stack auto-detection."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from service_modules.stack_detect import detect_project_stack  # noqa: E402


class StackDetectTests(unittest.TestCase):
    def test_detects_monorepo_flutter_and_nextjs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "apps" / "mobile").mkdir(parents=True)
            (root / "apps" / "mobile" / "pubspec.yaml").write_text("name: sample\n", encoding="utf-8")
            (root / "apps" / "admin").mkdir(parents=True)
            (root / "apps" / "admin" / "package.json").write_text(
                json.dumps({"dependencies": {"next": "14.0.0"}}), encoding="utf-8"
            )
            res = detect_project_stack(root)
            self.assertTrue(res["found"])
            self.assertEqual(len(res["matches"]), 2)
            stacks = {m["folder"]: m["stack"] for m in res["matches"]}
            self.assertEqual(stacks["apps/mobile"], "flutter")
            self.assertEqual(stacks["apps/admin"], "nextjs")

    def test_detects_root_node_api_and_missing_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "package.json").write_text(json.dumps({"name": "api"}), encoding="utf-8")
            res = detect_project_stack(root)
            self.assertEqual(res["stack"], "node-api")
            self.assertEqual(res["folder"], ".")
            self.assertEqual(res["workflow_template"], "api-node-deploy.yml")

        missing = detect_project_stack("/nonexistent/easycloud/path")
        self.assertFalse(missing["found"])
        self.assertEqual(missing["stack"], "unknown")


if __name__ == "__main__":
    unittest.main()
