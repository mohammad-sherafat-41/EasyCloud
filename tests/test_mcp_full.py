"""Tests for unified MCP registry, RBAC, approval gating, resources, and prompts."""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from service_modules import actions, artifacts, databases, functions, mcp_registry, store


@pytest.fixture(autouse=True)
def _isolated_store(tmp_path, monkeypatch):
    db_path = tmp_path / "controlplane.sqlite3"
    monkeypatch.setenv("MINICLOUD_DB_PATH", str(db_path))
    monkeypatch.setattr(store, "DB_PATH", db_path)
    monkeypatch.setattr(databases, "DB_ROOT", tmp_path / "data")
    monkeypatch.setenv("MINICLOUD_ARTIFACTS_ROOT", str(tmp_path / "artifacts"))
    monkeypatch.setattr(functions, "FUNCTION_ROOT", tmp_path / "functions")
    store.initialize()
    actions.initialize()


def test_registry_covers_all_domains_and_dynamic_actions():
    actions.register("echo_ping", "echo", description="Ping echo")
    tools = mcp_registry.list_all_tools()
    domains = {t["domain"] for t in tools}
    assert {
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
    names = {t["name"] for t in tools}
    assert "action_echo_ping" in names
    assert "k8s_build_android" in names
    assert "db_query" in names


def test_rbac_filtering_and_invocation():
    viewer_tools = {t["name"] for t in mcp_registry.list_tools_for_role("viewer")}
    assert "server_status" in viewer_tools
    assert "list_apps" in viewer_tools
    assert "delete_project" not in viewer_tools
    assert "users_list" not in viewer_tools

    operator_tools = {t["name"] for t in mcp_registry.list_tools_for_role("operator")}
    assert "deploy_service" in operator_tools
    assert "users_create" not in operator_tools

    ctx_viewer = {"actor": "v", "role": "viewer", "approved": False, "dash_req": lambda *_a, **_k: {}}
    with pytest.raises(PermissionError):
        mcp_registry.invoke_tool("delete_project", {"projectId": "p1"}, ctx_viewer)


def test_destructive_tool_requires_approval():
    called = []
    ctx = {
        "actor": "admin1",
        "role": "admin",
        "approved": False,
        "dash_req": lambda path, method="GET", body=None: called.append((path, method)) or {"ok": True},
    }
    res = mcp_registry.invoke_tool("delete_project", {"projectId": "demo"}, ctx)
    assert res.get("_approvalRequired") is True
    assert called == []

    ctx["approved"] = True
    res2 = mcp_registry.invoke_tool("delete_project", {"projectId": "demo"}, ctx)
    assert res2 == {"ok": True}
    assert called == [("/api/projects?id=demo", "DELETE")]


def test_resources_and_prompts():
    resources = mcp_registry.list_resources()
    uris = {r["uri"] for r in resources}
    assert "easycloud://apps" in uris
    assert "easycloud://tools" in uris

    read_res = mcp_registry.read_resource("easycloud://apps", {"role": "admin", "dash_req": lambda *_a: {}})
    assert read_res["mimeType"] == "application/json"
    assert "apps" in read_res["data"]

    prompts = {p["name"] for p in mcp_registry.list_prompts()}
    assert "cluster-health-audit" in prompts
    p = mcp_registry.get_prompt("deploy-repo", {"repo": "org/app"})
    assert "org/app" in p["messages"][0]["content"]["text"]


def test_mcp_server_module_loads():
    spec = importlib.util.spec_from_file_location(
        "mcp_server_mod",
        Path(__file__).resolve().parent.parent / "mcp-server" / "server.py",
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    res = mod.call_tool("list_apps", {}, actor="admin", role="admin", approved=True)
    assert "content" in res
