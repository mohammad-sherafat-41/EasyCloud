import os
import tempfile
import unittest
from pathlib import Path

class ServiceModuleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp=tempfile.TemporaryDirectory()
        os.environ["SERVICE_MODULES_DB_PATH"]=str(Path(cls.tmp.name)/"services.sqlite3")
        os.environ["SERVICE_DATABASE_ROOT"]=str(Path(cls.tmp.name)/"data")
        os.environ["FUNCTIONS_ROOT"]=str(Path(cls.tmp.name)/"functions")
        from service_modules import store
        store.initialize()

    @classmethod
    def tearDownClass(cls): cls.tmp.cleanup()

    def test_action_registry_and_mcp_projection(self):
        from service_modules import actions, mcp_tools
        action=actions.register("test.echo","echo",input_schema={"type":"object","required":["message"]})
        self.assertEqual(actions.invoke(action["id"],{"message":"hello"})["result"]["message"],"hello")
        self.assertIn("action_test_echo",[tool["name"] for tool in mcp_tools.list_tools()])

    def test_db_sqlite_adapter(self):
        from service_modules import databases
        databases.initialize()
        db=databases.register("testdb","sqlite",{"filename":"test.sqlite3"})
        databases.query(db["id"],"CREATE TABLE sample (value TEXT)",allow_write=True)
        databases.query(db["id"],"INSERT INTO sample(value) VALUES (?)",["ok"],allow_write=True)
        self.assertEqual(databases.query(db["id"],"SELECT value FROM sample")["rows"][0]["value"],"ok")

    def test_workflow_sequential(self):
        from service_modules import actions, workflows
        action=actions.register("workflow.echo","echo",input_schema={"type":"object"})
        workflow=workflows.register("simple",{"steps":[{"id":"one","action_id":action["id"],"inputs":{"hello":"world"}}],"outputs":{"final":{"$step":"one","path":"result.hello"}}})
        result=workflows.run(workflow["id"])
        self.assertEqual(result["outputs"]["final"],"world")

if __name__ == "__main__": unittest.main()
