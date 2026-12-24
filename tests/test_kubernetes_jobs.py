import json
import unittest
from unittest.mock import patch, Mock

from service_modules import kubernetes


class KubernetesJobProviderTests(unittest.TestCase):
    @patch("service_modules.kubernetes.subprocess.run")
    def test_create_job_uses_hardened_ephemeral_manifest(self, run):
        run.return_value = Mock(returncode=0, stdout='{"metadata":{"name":"apk-build","uid":"job-1"}}', stderr="")
        result = kubernetes.create_job(
            "apk-build", "builds", "gradle:8-jdk17",
            ["sh", "-lc"], args=["./gradlew assembleRelease"],
            env={"CI": "true"},
            secret_env=[{"name": "SIGNING_KEY", "secret_name": "android-signing", "secret_key": "keystore"}],
        )
        manifest = json.loads(run.call_args.kwargs["input"])
        pod = manifest["spec"]["template"]["spec"]
        container = pod["containers"][0]
        self.assertFalse(pod["automountServiceAccountToken"])
        self.assertTrue(container["securityContext"]["readOnlyRootFilesystem"])
        self.assertEqual(container["securityContext"]["capabilities"]["drop"], ["ALL"])
        signing_env = next(item for item in container["env"] if item["name"] == "SIGNING_KEY")
        self.assertEqual(signing_env["valueFrom"]["secretKeyRef"]["name"], "android-signing")
        self.assertEqual(result["uid"], "job-1")

    @patch("service_modules.kubernetes.subprocess.run")
    def test_source_snapshot_secret_enables_verified_init_container(self, run):
        run.return_value = Mock(returncode=0, stdout='{"metadata":{"name":"apk-build"}}', stderr="")
        kubernetes.create_job(
            "apk-build", "builds", "android-builder@sha256:abc",
            ["/usr/local/bin/build-apk"],
            source_snapshot_secret={"name": "apk-source"},
        )
        manifest = json.loads(run.call_args.kwargs["input"])
        pod = manifest["spec"]["template"]["spec"]
        init = pod["initContainers"][0]
        self.assertEqual(init["name"], "source-snapshot")
        self.assertIn("SNAPSHOT_SHA256", [item["name"] for item in init["env"]])
        self.assertIn("workspace", [item["name"] for item in init["volumeMounts"]])

    def test_rejects_unsafe_job_inputs(self):
        with self.assertRaises(ValueError):
            kubernetes.create_job("../escape", "default", "image", ["run"])
        with self.assertRaises(ValueError):
            kubernetes.create_job("valid", "default", "image", "shell command")
        with self.assertRaises(ValueError):
            kubernetes.create_job("valid", "default", "image", ["run"],
                                  secret_env=[{"name": "TOKEN", "secret_name": "../bad", "secret_key": "key"}])

    @patch("service_modules.kubernetes.subprocess.run")
    def test_list_jobs_uses_managed_by_selector(self, run):
        run.return_value = Mock(returncode=0, stdout='{"items":[{"metadata":{"name":"apk-1"}}]}', stderr="")
        items = kubernetes.list_jobs("builds")
        self.assertEqual(items[0]["metadata"]["name"], "apk-1")
        self.assertIn("app.kubernetes.io/managed-by=mini-cloud", run.call_args.args[0])

    @patch("service_modules.kubernetes.subprocess.run")
    def test_delete_job(self, run):
        run.return_value = Mock(returncode=0, stdout='{"status":"Success"}', stderr="")
        result = kubernetes.delete_job("build-123", "builds")
        self.assertEqual(result["status"], "Success")
        self.assertIn("delete", run.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
