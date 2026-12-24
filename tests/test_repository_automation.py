import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


class RepositoryAutomationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        os.environ["SERVICE_MODULES_DB_PATH"] = str(Path(cls.tmp.name) / "automation.sqlite3")
        from service_modules import store, git_sources, workflows, automation
        store.initialize()
        git_sources.initialize()
        workflows.initialize()
        automation.initialize()
        cls.git_sources = git_sources
        cls.workflows = workflows
        cls.automation = automation

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def setUp(self):
        self.source = self.git_sources.add_source(
            "repo", "https://github.com/example/project.git", "main"
        )
        self.workflow = self.workflows.register(
            "echo", {"steps": [{"id": "step1", "action_id": self._action_id()}]}
        )

    def _action_id(self):
        from service_modules import actions
        return actions.register("automation.echo", "echo", input_schema={"type": "object"})["id"]

    @patch("service_modules.automation.workflows.run")
    def test_folder_rule_dispatches_once(self, run):
        run.return_value = {"run_id": "run-1", "status": "succeeded"}
        rule = self.automation.add_rule(
            self.source["id"], "Android folder", self.workflow["id"],
            include=["mobile/**"], exclude=["**/build/**"],
        )
        event = {
            "source_id": self.source["id"], "event_id": "event-1",
            "new_sha": "abc123", "changed": True, "initial": False,
            "changed_paths": ["mobile/app/Main.kt", "backend/api.py"],
        }
        first = self.automation.process_sync_result(event)
        second = self.automation.process_sync_result(event)
        self.assertEqual(first[0]["status"], "succeeded")
        self.assertEqual(second[0]["status"], "duplicate")
        self.assertEqual(run.call_count, 1)
        self.assertEqual(first[0]["matched_paths"], ["mobile/app/Main.kt"])

    @patch("service_modules.automation.workflows.run")
    def test_history_rewrite_triggers_full_rescan(self, run):
        run.return_value = {"run_id": "run-2", "status": "queued"}
        self.automation.add_rule(self.source["id"], "All files", self.workflow["id"])
        result = self.automation.process_sync_result({
            "source_id": self.source["id"], "event_id": "event-rewrite",
            "new_sha": "def456", "changed": True, "initial": False,
            "changed_paths": [], "history_rewritten": True,
        })
        self.assertEqual(result[0]["status"], "queued")
        self.assertEqual(run.call_args.args[1]["history_rewritten"], "true")

    def test_initial_sync_does_not_dispatch(self):
        self.automation.add_rule(self.source["id"], "All files", self.workflow["id"])
        self.assertEqual(self.automation.process_sync_result({
            "source_id": self.source["id"], "initial": True, "changed": False
        }), [])


if __name__ == "__main__":
    unittest.main()
