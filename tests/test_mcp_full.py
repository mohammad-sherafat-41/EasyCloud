"""Tests for unified MCP registry, RBAC, approval gating, resources, and prompts."""
from __future__ import annotations

import importlib.util
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from service_modules import actions, databases, functions, mcp_registry, store


class McpFullTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        tmp_path = Path(self._tmp.name)
        self._db_path = tmp_path / "controlplane.sqlite3"
        self._patches = [
            mock.patch.dict(
                os.environ,
                {
                    "MINICLOUD_DB_PATH": str(self._db_path),
                    "MINICLOUD_ARTIFACTS_ROOT": str(tmp_path / "artifacts"),
                },
            ),
            mock.patch.object(store, "DB_PATH", self._db_path),
            mock.patch.object(databases, "DB_ROOT", tmp_path / "data"),
            mock.patch.object(functions, "FUNCTION_ROOT", tmp_path / "functions"),
        ]
        for p in self._patches:
            p.start()
        store.initialize()
        actions.initialize()

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def test_registry_covers_all_domains_and_dynamic_actions(self):
        actions.register("echo_ping", "echo", description="Ping echo")
        tools = mcp_registry.list_all_tools()
        domains = {t["domain"] for t in tools}
        self.assertTrue(
            {
                "system",
                "projects",
                "repos",
                "apps",
                "kubernetes",
                "databases",
                "functions",
                "workflows",
                "automation",
                "artifacts",
                "gateway",
                "ai_automation",
                "admin",
                "actions",
            }.issubset(domains)
        )
        names = {t["name"] for t in tools}
        self.assertIn("action_echo_ping", names)
        self.assertIn("k8s_build_android", names)
        self.assertIn("db_query", names)

    def test_rbac_filtering_and_invocation(self):
        viewer_tools = {t["name"] for t in mcp_registry.list_tools_for_role("viewer")}
        self.assertIn("server_status", viewer_tools)
        self.assertIn("list_apps", viewer_tools)
        self.assertNotIn("delete_project", viewer_tools)
        self.assertNotIn("users_list", viewer_tools)

        operator_tools = {t["name"] for t in mcp_registry.list_tools_for_role("operator")}
        self.assertIn("deploy_service", operator_tools)
        self.assertNotIn("users_create", operator_tools)

        ctx_viewer = {"actor": "v", "role": "viewer", "approved": False, "dash_req": lambda *_a, **_k: {}}
        with self.assertRaises(PermissionError):
            mcp_registry.invoke_tool("delete_project", {"projectId": "p1"}, ctx_viewer)

    def test_destructive_tool_requires_approval(self):
        called = []
        ctx = {
            "actor": "admin1",
            "role": "admin",
            "approved": False,
            "dash_req": lambda path, method="GET", body=None: called.append((path, method)) or {"ok": True},
        }
        res = mcp_registry.invoke_tool("delete_project", {"projectId": "demo"}, ctx)
        self.assertTrue(res.get("_approvalRequired"))
        self.assertEqual(called, [])

        ctx["approved"] = True
        res2 = mcp_registry.invoke_tool("delete_project", {"projectId": "demo"}, ctx)
        self.assertEqual(res2, {"ok": True})
        self.assertEqual(called, [("/api/projects?id=demo", "DELETE")])

    def test_resources_and_prompts(self):
        resources = mcp_registry.list_resources()
        uris = {r["uri"] for r in resources}
        self.assertIn("easycloud://apps", uris)
        self.assertIn("easycloud://tools", uris)

        read_res = mcp_registry.read_resource("easycloud://apps", {"role": "admin", "dash_req": lambda *_a: {}})
        self.assertEqual(read_res["mimeType"], "application/json")
        self.assertIn("apps", read_res["data"])

        prompts = {p["name"] for p in mcp_registry.list_prompts()}
        self.assertIn("cluster-health-audit", prompts)
        p = mcp_registry.get_prompt("deploy-repo", {"repo": "org/app"})
        self.assertIn("org/app", p["messages"][0]["content"]["text"])

    def test_mcp_server_module_loads(self):
        spec = importlib.util.spec_from_file_location(
            "mcp_server_mod",
            Path(__file__).resolve().parent.parent / "mcp-server" / "server.py",
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        res = mod.call_tool("list_apps", {}, actor="admin", role="admin", approved=True)
        self.assertIn("content", res)


if __name__ == "__main__":
    unittest.main()
