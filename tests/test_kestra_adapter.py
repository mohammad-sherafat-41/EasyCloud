import os
import unittest
from unittest.mock import patch

from service_modules import kestra


class KestraAdapterTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {
            "KESTRA_URL": "http://kestra.internal:8080",
            "KESTRA_TENANT": "main",
            "KESTRA_USERNAME": "mini-cloud",
            "KESTRA_PASSWORD": "test-password",
        })
        self.env.start()

    def tearDown(self):
        self.env.stop()

    @patch("service_modules.kestra._request")
    def test_trigger_uses_native_execution_endpoint(self, request):
        request.return_value = (200, {"id": "exec-123", "state": {"current": "CREATED"}})
        result = kestra.trigger("infra.build", "android_apk", {"ref": "main", "commit": "abc123"})
        self.assertEqual(result["id"], "exec-123")
        args = request.call_args.args
        self.assertEqual(args[0], "POST")
        self.assertIn("/api/v1/main/executions/infra.build/android_apk", args[1])
        self.assertIn(b'name="ref"', args[2])
        self.assertIn(b'main', args[2])

    @patch("service_modules.kestra._request")
    def test_execution_lookup_and_cancel(self, request):
        request.return_value = (200, {"id": "exec-123"})
        self.assertEqual(kestra.get_execution("exec-123")["id"], "exec-123")
        self.assertEqual(request.call_args.args[0], "GET")
        kestra.cancel_execution("exec-123")
        self.assertEqual(request.call_args.args[0], "DELETE")

    def test_rejects_bad_inputs_and_flow_ids(self):
        with self.assertRaises(ValueError):
            kestra.trigger("infra", "../bad", {})
        with self.assertRaises(ValueError):
            kestra.trigger("infra", "build", {"bad key": "x"})
        with self.assertRaises(ValueError):
            kestra.trigger("infra", "build", {"large": {"nested": "value"}})

    def test_requires_url(self):
        with patch.dict(os.environ, {"KESTRA_URL": ""}):
            with self.assertRaises(RuntimeError):
                kestra.health()


if __name__ == "__main__":
    unittest.main()
