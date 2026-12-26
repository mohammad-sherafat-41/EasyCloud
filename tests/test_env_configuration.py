"""Tests for environment-driven EasyCloud configuration and zero-leak sanitization."""
import base64
import os
from pathlib import Path
import sys
import unittest
from unittest import mock


REPO_ROOT = Path(__file__).resolve().parents[1]
DASHBOARD_DIR = REPO_ROOT / "dashboard"
if str(DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(DASHBOARD_DIR))


class EnvConfigurationTests(unittest.TestCase):
    def test_integrations_db_supports_custom_and_legacy_aad_decryption(self):
        import integrations_db

        key = base64.urlsafe_b64encode(b"0" * 32).decode()
        with mock.patch.dict(
            os.environ,
            {
                "DASHBOARD_SECRET_KEY": key,
                "EASYCLOUD_INTEGRATION_AAD": "legacy-private-fork-v1",
                "EASYCLOUD_LEGACY_INTEGRATION_AAD": "",
            },
            clear=False,
        ):
            legacy_ciphertext = integrations_db._seal("ghp_example_token_123")

        with mock.patch.dict(
            os.environ,
            {
                "DASHBOARD_SECRET_KEY": key,
                "EASYCLOUD_INTEGRATION_AAD": "easycloud-integration-v1",
                "EASYCLOUD_LEGACY_INTEGRATION_AAD": "legacy-private-fork-v1",
            },
            clear=False,
        ):
            self.assertEqual(integrations_db._open(legacy_ciphertext), "ghp_example_token_123")
            fresh_ciphertext = integrations_db._seal("ghp_fresh_token_456")
            self.assertEqual(integrations_db._open(fresh_ciphertext), "ghp_fresh_token_456")

    def test_integrations_db_user_agent_is_configurable(self):
        import integrations_db

        with mock.patch.dict(os.environ, {"EASYCLOUD_USER_AGENT": "custom-cloud-dash"}, clear=False):
            self.assertEqual(integrations_db._user_agent(), "custom-cloud-dash")

    def test_workflow_templates_use_standard_default_ssh_port(self):
        templates_dir = REPO_ROOT / "workflow-templates"
        for name in ("api-node-deploy.yml", "docker-compose-deploy.yml", "web-nextjs-deploy.yml"):
            text = (templates_dir / name).read_text(encoding="utf-8")
            self.assertIn("secrets.DEPLOY_PORT || '22'", text, f"Expected standard SSH port default in {name}")

    def test_env_example_documents_key_runtime_overrides(self):
        env_example = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
        for var in (
            "EASYCLOUD_HOST_NAME",
            "EASYCLOUD_DOMAIN",
            "EASYCLOUD_BASE_DOMAIN",
            "EASYCLOUD_MCP_SERVICE",
            "EASYCLOUD_DEFAULT_REPOS",
            "EASYCLOUD_INTEGRATION_AAD",
            "EASYCLOUD_LEGACY_INTEGRATION_AAD",
            "DASHBOARD_SECRET_KEY",
        ):
            self.assertIn(var, env_example)


if __name__ == "__main__":
    unittest.main()
