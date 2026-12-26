"""Tests for agent_db, streaming llm_client, and agent_orchestrator approval flow."""
from __future__ import annotations

import base64
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

_DASH_DIR = str(Path(__file__).resolve().parent.parent / "dashboard")
if _DASH_DIR not in sys.path:
    sys.path.insert(0, _DASH_DIR)

try:
    import agent_db
    import agent_orchestrator
    import auth_db
    _HAS_CRYPTO = True
except ModuleNotFoundError:
    _HAS_CRYPTO = False

from service_modules import actions, store


@unittest.skipUnless(_HAS_CRYPTO, "cryptography package not installed in this Python environment")
class AgentOrchestratorTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        tmp_path = Path(self._tmp.name)
        dash_db = tmp_path / "dashboard.sqlite3"
        cp_db = tmp_path / "controlplane.sqlite3"
        self._patches = [
            mock.patch.dict(
                os.environ,
                {
                    "DASHBOARD_DB_PATH": str(dash_db),
                    "MINICLOUD_DB_PATH": str(cp_db),
                    "DASHBOARD_SECRET_KEY": base64.urlsafe_b64encode(b"0" * 32).decode(),
                },
            ),
            mock.patch.object(auth_db, "DB_PATH", dash_db),
            mock.patch.object(store, "DB_PATH", cp_db),
        ]
        for p in self._patches:
            p.start()
        auth_db.initialize()
        agent_db.initialize()
        store.initialize()
        actions.initialize()

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def test_agent_db_provider_encryption_and_session_lifecycle(self):
        prov = agent_db.add_provider("My OpenAI", "openai", "gpt-4o-mini", api_key="sk-secret-123", is_default=True)
        self.assertTrue(prov["has_api_key"])
        resolved = agent_db.resolve_provider(prov["id"])
        self.assertEqual(resolved["api_key"], "sk-secret-123")

        sess = agent_db.create_session("alice", title="Test Session", provider_id=prov["id"])
        self.assertEqual(sess["status"], "idle")
        agent_db.add_message(sess["id"], "user", "hello")
        detail = agent_db.get_session_detail(sess["id"], "alice")
        self.assertEqual(len(detail["messages"]), 1)

    def test_orchestrator_streams_and_gates_destructive_tool(self):
        turn_counter = {"n": 0}

        class MockLLMHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                turn_counter["n"] += 1
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                if turn_counter["n"] == 1:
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
            prov = agent_db.add_provider(
                "Mock", "openai", "mock-model", base_url=f"http://127.0.0.1:{port}", api_key="sk-test", is_default=True
            )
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

            with mock.patch.object(agent_orchestrator, "_mcp_rpc", fake_mcp_rpc):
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

            self.assertIsNotNone(approval_id)
            self.assertIn("approval_required", events)
            self.assertIn("assistant_done", events)
            self.assertEqual(mcp_calls, [("delete_app", False), ("delete_app", True)])
            detail = agent_db.get_session_detail(sess["id"], "admin")
            self.assertTrue(any(m["role"] == "assistant" and "Done deleting app-1." in m["content"] for m in detail["messages"]))
        finally:
            srv.shutdown()


if __name__ == "__main__":
    unittest.main()
