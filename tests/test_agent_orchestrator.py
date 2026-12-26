"""Tests for agent_db, streaming llm_client, and agent_orchestrator approval flow."""
from __future__ import annotations

import base64
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import agent_db
import agent_orchestrator
import auth_db
from service_modules import actions, store


@pytest.fixture(autouse=True)
def _isolated_dbs(tmp_path, monkeypatch):
    dash_db = tmp_path / "dashboard.sqlite3"
    cp_db = tmp_path / "controlplane.sqlite3"
    monkeypatch.setenv("DASHBOARD_DB_PATH", str(dash_db))
    monkeypatch.setenv("MINICLOUD_DB_PATH", str(cp_db))
    monkeypatch.setenv("DASHBOARD_SECRET_KEY", base64.urlsafe_b64encode(b"0" * 32).decode())
    monkeypatch.setattr(auth_db, "DB_PATH", dash_db)
    monkeypatch.setattr(store, "DB_PATH", cp_db)
    auth_db.initialize()
    agent_db.initialize()
    store.initialize()
    actions.initialize()


def test_agent_db_provider_encryption_and_session_lifecycle():
    prov = agent_db.add_provider("My OpenAI", "openai", "gpt-4o-mini", api_key="sk-secret-123", is_default=True)
    assert prov["has_api_key"] is True
    resolved = agent_db.resolve_provider(prov["id"])
    assert resolved["api_key"] == "sk-secret-123"

    sess = agent_db.create_session("alice", title="Test Session", provider_id=prov["id"])
    assert sess["status"] == "idle"
    agent_db.add_message(sess["id"], "user", "hello")
    detail = agent_db.get_session_detail(sess["id"], "alice")
    assert len(detail["messages"]) == 1


def test_orchestrator_streams_and_gates_destructive_tool(monkeypatch):
    turn_counter = {"n": 0}

    class MockLLMHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            turn_counter["n"] += 1
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            if turn_counter["n"] == 1:
                # Request a destructive MCP tool
                chunk = {
                    "choices": [{
                        "delta": {
                            "tool_calls": [{
                                "index": 0,
                                "id": "call_1",
                                "function": {"name": "delete_app", "arguments": '{"app_id":"app-1"}'},
                            }]
                        }
                    }]
                }
                self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
                self.wfile.write(b"data: [DONE]\n\n")
            else:
                chunk = {"choices": [{"delta": {"content": "Done deleting app-1."}}]}
                self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
                self.wfile.write(b"data: [DONE]\n\n")

        def log_message(self, *args):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), MockLLMHandler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()

    try:
        port = srv.server_address[1]
        prov = agent_db.add_provider("Mock", "openai", "mock-model", base_url=f"http://127.0.0.1:{port}", api_key="sk-test", is_default=True)
        sess = agent_db.create_session("admin", title="Approval Test", provider_id=prov["id"])

        mcp_calls = []

        def fake_mcp_rpc(method, params, *, actor, role, approved=False):
            if method == "tools/list":
                return {"tools": [{"name": "delete_app", "description": "Delete app", "inputSchema": {"type": "object", "properties": {"app_id": {"type": "string"}}}}]}
            if method == "tools/call":
                mcp_calls.append((params["name"], approved))
                if not approved:
                    return {"content": [{"type": "text", "text": "approval required"}], "_meta": {"approvalRequired": True}}
                return {"content": [{"type": "text", "text": '{"deleted": true}'}]}
            return {}

        monkeypatch.setattr(agent_orchestrator, "_mcp_rpc", fake_mcp_rpc)

        q = agent_orchestrator.subscribe(sess["id"])
        user = {"id": 1, "username": "admin", "role": "admin"}
        agent_orchestrator.start_turn(sess["id"], user, "Delete app-1", provider_id=prov["id"], lang="en")

        events = []
        approval_id = None
        deadline = time.time() + 10
        while time.time() < deadline:
            evt = q.get(timeout=5)
            events.append(evt["event"])
            if evt["event"] == "approval_required":
                approval_id = evt["data"]["id"]
                agent_orchestrator.resolve_approval(approval_id, "approve", "admin")
            if evt["event"] == "assistant_done":
                break

        assert approval_id is not None
        assert "approval_required" in events
        assert "assistant_done" in events
        assert mcp_calls == [("delete_app", False), ("delete_app", True)]
        detail = agent_db.get_session_detail(sess["id"], "admin")
        assert any(m["role"] == "assistant" and "Done deleting app-1." in m["content"] for m in detail["messages"])
    finally:
        srv.shutdown()
