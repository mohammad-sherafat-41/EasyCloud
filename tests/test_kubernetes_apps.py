import json
import unittest
from unittest.mock import Mock, patch

from service_modules import kubernetes


class KubernetesApplicationTests(unittest.TestCase):
    @patch("service_modules.kubernetes.subprocess.run")
    def test_apply_deployment_and_service_manifests(self, run):
        run.return_value = Mock(returncode=0, stdout='{"kind":"Deployment"}', stderr="")
        result = kubernetes.apply_application(
            "catalog-api", "apps", "registry.example/catalog@sha256:" + "a" * 64,
            8080, replicas=2, host="catalog.example.com",
            tls_secret="catalog-tls",
        )
        self.assertEqual(result["status"], "applied")
        self.assertEqual(run.call_count, 3)
        deployment = json.loads(run.call_args_list[0].kwargs["input"])
        pod = deployment["spec"]["template"]["spec"]
        self.assertFalse(pod["automountServiceAccountToken"])
        self.assertEqual(pod["containers"][0]["securityContext"]["capabilities"]["drop"], ["ALL"])
        ingress = json.loads(run.call_args_list[2].kwargs["input"])
        self.assertEqual(ingress["spec"]["tls"][0]["secretName"], "catalog-tls")

    def test_rejects_invalid_host_and_ports(self):
        with self.assertRaises(ValueError):
            kubernetes.apply_ingress("app", "apps", "bad host", "app", 8080)
        with self.assertRaises(ValueError):
            kubernetes.apply_service("app", "apps", 70000)


if __name__ == "__main__":
    unittest.main()
