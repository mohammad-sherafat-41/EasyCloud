import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


class KestraWorkflowFacadeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        os.environ["SERVICE_MODULES_DB_PATH"] = str(Path(cls.tmp.name) / "workflow.sqlite3")
        from service_modules import store, workflows
        store.initialize()
        workflows.initialize()
        cls.workflows = workflows

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    @patch("service_modules.workflows.kestra.trigger")
    def test_register_and_run_kestra_flow(self, trigger):
        trigger.return_value = {"id": "kestra-exec-1", "state": {"current": "CREATED"}}
        flow = self.workflows.register_kestra("Android build", "mobile.build", "apk")
        self.assertEqual(flow["engine"], "kestra")
        result = self.workflows.run(flow["id"], {"ref": "main"})
        self.assertEqual(result["status"], "queued")
        self.assertEqual(result["external_execution_id"], "kestra-exec-1")
        self.assertEqual(trigger.call_args.args, ("mobile.build", "apk", {"ref": "main"}))

    @patch("service_modules.workflows.kestra.get_execution")
    def test_refresh_external_run(self, get_execution):
        get_execution.return_value = {"id": "kestra-exec-2", "state": {"current": "SUCCESS"}}
        with patch("service_modules.workflows.kestra.trigger",
                   return_value={"id": "kestra-exec-2", "state": {"current": "RUNNING"}}):
            flow = self.workflows.register_kestra("Web build", "web.build", "release")
            run = self.workflows.run(flow["id"])
        refreshed = self.workflows.refresh_run(run["run_id"])
        self.assertEqual(refreshed["status"], "succeeded")

    @patch("service_modules.workflows.kestra.cancel_execution")
    def test_cancel_external_run(self, cancel):
        cancel.return_value = {"message": "kill requested"}
        with patch("service_modules.workflows.kestra.trigger",
                   return_value={"id": "kestra-exec-3", "state": {"current": "RUNNING"}}):
            flow = self.workflows.register_kestra("Cancel test", "ops", "long_task")
            run = self.workflows.run(flow["id"])
        result = self.workflows.cancel_run(run["run_id"])
        self.assertEqual(result["status"], "cancelling")
        cancel.assert_called_once_with("kestra-exec-3")


if __name__ == "__main__":
    unittest.main()
