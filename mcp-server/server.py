#!/usr/bin/env python3
"""Streamable HTTP MCP Server for EasyCloud (Dual-mode Auth, Full Cloud Coverage)."""
import hmac
import json
import os
import sys
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from service_modules import mcp_registry

ENV_FILE = Path(os.environ.get("EASYCLOUD_ENV_FILE", "/opt/apps/ai-automation/.env"))
DASH_URL = os.environ.get("EASYCLOUD_DASH_URL", "http://127.0.0.1:8090")


def _read_env_var(key: str) -> str:
    if os.environ.get(key):
        return os.environ[key]
    try:
        if ENV_FILE.exists():
            for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
                if line.startswith(f"{key}="):
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return ""


def load_token() -> str:
    return _read_env_var("MCP_API_TOKEN")


def load_internal_secret() -> str:
    return _read_env_var("EASYCLOUD_INTERNAL_SECRET") or load_token()


def make_dash_req(actor: str = "", role: str = "admin"):
    internal_secret = load_internal_secret()

    def dash_req(path: str, method: str = "GET", body: dict | None = None) -> dict:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {}
        if data is not None:
            headers["Content-Type"] = "application/json"
        if internal_secret:
            headers["X-EasyCloud-Internal-Secret"] = internal_secret
        if actor:
            headers["X-EasyCloud-Actor"] = actor
        if role:
            headers["X-EasyCloud-Role"] = role
        req = urllib.request.Request(f"{DASH_URL}{path}", data=data, method=method, headers=headers)
        with urllib.request.urlopen(req, timeout=180) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}

    return dash_req


def n8n_webhook(webhook_path: str, payload: dict) -> dict:
    wp = str(webhook_path or "").lstrip("/")
    req = urllib.request.Request(
        f"http://127.0.0.1:5678/n8n/webhook/{wp}",
        data=json.dumps(payload or {}).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return {"status": resp.status, "body": resp.read().decode("utf-8", errors="replace")}


def build_ctx(actor: str, role: str, approved: bool) -> dict:
    return {
        "actor": actor,
        "role": role,
        "approved": approved,
        "dash_req": make_dash_req(actor=actor, role=role),
        "n8n_webhook": n8n_webhook,
    }


def call_tool(name: str, args: dict, *, actor: str = "mcp-client", role: str = "admin", approved: bool = True) -> dict:
    ctx = build_ctx(actor, role, approved)
    res = mcp_registry.invoke_tool(name, args or {}, ctx)
    if isinstance(res, dict) and res.get("_approvalRequired"):
        return {
            "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}],
            "_meta": {"approvalRequired": True, "tool": name, "arguments": args or {}},
        }
    return {"content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2, default=str)}]}


class Handler(BaseHTTPRequestHandler):
    def send_json(self, code: int, payload: dict):
        body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.end_headers()
        self.wfile.write(body)

    def authenticate(self) -> tuple[bool, str, str, bool]:
        """Return (ok, actor, role, is_internal)."""
        internal_secret = load_internal_secret()
        supplied_internal = self.headers.get("X-EasyCloud-Internal-Secret", "")
        if internal_secret and supplied_internal and hmac.compare_digest(supplied_internal, internal_secret):
            actor = self.headers.get("X-EasyCloud-Actor", "").strip() or "internal-agent"
            role = self.headers.get("X-EasyCloud-Role", "").strip() or "viewer"
            if role not in mcp_registry.ROLE_PERMISSIONS:
                role = "viewer"
            return True, actor, role, True

        token = load_token()
        auth = self.headers.get("Authorization", "")
        if token and auth.startswith("Bearer ") and hmac.compare_digest(auth[7:], token):
            return True, "external-mcp", "admin", False
        return False, "", "viewer", False

    def do_GET(self):
        if self.path == "/mcp/health":
            tools = mcp_registry.list_all_tools()
            return self.send_json(
                200,
                {
                    "status": "ok",
                    "protocol": "mcp-http-jsonrpc-2.0",
                    "tool_count": len(tools),
                },
            )
        ok, _actor, role, _internal = self.authenticate()
        if not ok:
            return self.send_json(401, {"error": "Unauthorized"})
        tools = mcp_registry.list_tools_for_role(role)
        return self.send_json(
            200,
            {
                "name": "easycloud-host-mcp",
                "version": "2.0.0",
                "transport": "streamable-http",
                "tools": [t["name"] for t in tools],
                "resources": [r["uri"] for r in mcp_registry.list_resources()],
                "prompts": [p["name"] for p in mcp_registry.list_prompts()],
            },
        )

    def do_POST(self):
        ok, actor, role, is_internal = self.authenticate()
        if not ok:
            return self.send_json(401, {"error": "Unauthorized"})
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            msg = json.loads(raw.decode("utf-8"))
        except Exception:
            return self.send_json(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})

        req_id = msg.get("id")
        method = msg.get("method", "")
        params = msg.get("params") or {}

        if method == "initialize":
            return self.send_json(
                200,
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {"tools": {}, "resources": {}, "prompts": {}},
                        "serverInfo": {"name": "easycloud-host-mcp", "version": "2.0.0"},
                    },
                },
            )
        if method == "notifications/initialized":
            self.send_response(204)
            self.end_headers()
            return
        if method == "ping":
            return self.send_json(200, {"jsonrpc": "2.0", "id": req_id, "result": {}})
        if method == "tools/list":
            return self.send_json(
                200,
                {"jsonrpc": "2.0", "id": req_id, "result": {"tools": mcp_registry.list_tools_for_role(role)}},
            )
        if method == "tools/call":
            approved = True if not is_internal else self.headers.get("X-EasyCloud-Approved", "").lower() == "true"
            try:
                result = call_tool(
                    params.get("name", ""),
                    params.get("arguments") or {},
                    actor=actor,
                    role=role,
                    approved=approved,
                )
                return self.send_json(200, {"jsonrpc": "2.0", "id": req_id, "result": result})
            except PermissionError as e:
                return self.send_json(
                    200,
                    {"jsonrpc": "2.0", "id": req_id, "result": {"isError": True, "content": [{"type": "text", "text": str(e)}]}},
                )
            except Exception as e:
                return self.send_json(
                    200,
                    {"jsonrpc": "2.0", "id": req_id, "result": {"isError": True, "content": [{"type": "text", "text": str(e)}]}},
                )
        if method == "resources/list":
            return self.send_json(
                200,
                {"jsonrpc": "2.0", "id": req_id, "result": {"resources": mcp_registry.list_resources()}},
            )
        if method == "resources/read":
            try:
                res = mcp_registry.read_resource(params.get("uri", ""), build_ctx(actor, role, False))
                return self.send_json(
                    200,
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "contents": [
                                {
                                    "uri": res["uri"],
                                    "mimeType": res["mimeType"],
                                    "text": json.dumps(res["data"], ensure_ascii=False, indent=2, default=str),
                                }
                            ]
                        },
                    },
                )
            except Exception as e:
                return self.send_json(200, {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": str(e)}})
        if method == "prompts/list":
            return self.send_json(
                200,
                {"jsonrpc": "2.0", "id": req_id, "result": {"prompts": mcp_registry.list_prompts()}},
            )
        if method == "prompts/get":
            try:
                res = mcp_registry.get_prompt(params.get("name", ""), params.get("arguments") or {})
                return self.send_json(200, {"jsonrpc": "2.0", "id": req_id, "result": res})
            except Exception as e:
                return self.send_json(200, {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": str(e)}})

        return self.send_json(
            404, {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}
        )

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    host = os.environ.get("MCP_HOST", "127.0.0.1")
    port = int(os.environ.get("MCP_PORT", "8095"))
    ThreadingHTTPServer((host, port), Handler).serve_forever()
