#!/usr/bin/env python3
"""Streamable HTTP MCP Server for EasyCloud & n8n (Bearer Token protected)."""
import json
import os
import subprocess
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ENV_FILE = Path(os.environ.get("EASYCLOUD_AI_ENV_FILE", "/opt/apps/ai-automation/.env"))
DASH_URL = os.environ.get("EASYCLOUD_DASH_URL", "http://127.0.0.1:8090")
MCP_SERVER_NAME = os.environ.get("EASYCLOUD_MCP_NAME", "easycloud-host-mcp").strip() or "easycloud-host-mcp"

def load_token() -> str:
    if os.environ.get("MCP_API_TOKEN"):
        return os.environ["MCP_API_TOKEN"]
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            if line.startswith("MCP_API_TOKEN="):
                return line.split("=", 1)[1].strip().strip('"')
    return ""

MCP_TOKEN = load_token()

TOOLS = [
    {
        "name": "server_status",
        "description": "Get EasyCloud host system resources (RAM, disk, load), systemd services, k8s readiness, and Docker containers.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "list_projects",
        "description": "List all configured projects and services on EasyCloud along with available GitHub repositories.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "deploy_service",
        "description": "Deploy a service in a project from its configured GitHub repository and branch using git + docker compose.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "projectId": {"type": "string", "description": "Project ID (e.g. 'web-app' or 'api-service')"},
                "serviceId": {"type": "string", "description": "Service ID inside the project"},
            },
            "required": ["projectId", "serviceId"],
        },
    },
    {
        "name": "service_action",
        "description": "Run restart, stop, or logs on a configured service.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "projectId": {"type": "string"},
                "serviceId": {"type": "string"},
                "action": {"type": "string", "enum": ["restart", "stop", "logs"]},
            },
            "required": ["projectId", "serviceId", "action"],
        },
    },
    {
        "name": "list_repos",
        "description": "List or search available GitHub repositories that can be selected when adding a service.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Optional case-insensitive substring filter on repo name"}
            }
        },
    },
    {
        "name": "add_project",
        "description": "Create a new project container to organize services.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Project display name"},
                "description": {"type": "string", "description": "Optional project description"}
            },
            "required": ["name"]
        },
    },
    {
        "name": "delete_project",
        "description": "Delete a project by projectId.",
        "inputSchema": {
            "type": "object",
            "properties": {"projectId": {"type": "string"}},
            "required": ["projectId"]
        },
    },
    {
        "name": "add_service",
        "description": "Add a service to a project by choosing a GitHub repo, branch, and port.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "projectId": {"type": "string", "description": "Target project ID"},
                "name": {"type": "string", "description": "Service name (alphanumeric, ., _, -)"},
                "repo": {"type": "string", "description": "GitHub repository in owner/name format"},
                "branch": {"type": "string", "description": "Git branch (default: main)"},
                "port": {"type": "string", "description": "Service port (e.g. 3000)"}
            },
            "required": ["projectId", "name", "repo"]
        },
    },
    {
        "name": "delete_service",
        "description": "Remove a service from a project.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "projectId": {"type": "string"},
                "serviceId": {"type": "string"}
            },
            "required": ["projectId", "serviceId"]
        },
    },
    {
        "name": "trigger_n8n_webhook",
        "description": "Trigger an n8n webhook workflow on EasyCloud by webhook path.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "webhookPath": {"type": "string", "description": "Webhook path under /n8n/webhook/<path>"},
                "payload": {"type": "object", "description": "JSON payload to send"},
            },
            "required": ["webhookPath"],
        },
    },
]

def dash_req(path: str, method: str = "GET", body: dict | None = None) -> dict:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        f"{DASH_URL}{path}",
        data=data,
        method=method,
        headers={"Content-Type": "application/json"} if data else {},
    )
    with urllib.request.urlopen(req, timeout=180) as resp:
        return json.loads(resp.read().decode("utf-8"))

def call_tool(name: str, args: dict) -> dict:
    if name == "server_status":
        res = dash_req("/api/status")
    elif name == "list_projects":
        res = dash_req("/api/projects")
    elif name == "list_repos":
        repos = dash_req("/api/projects").get("repos", [])
        q = str(args.get("query", "")).strip().lower()
        if q:
            repos = [r for r in repos if q in r.get("repo", "").lower()]
        res = {"count": len(repos), "repos": repos}
    elif name == "add_project":
        res = dash_req("/api/projects", "POST", args)
    elif name == "delete_project":
        import urllib.parse
        res = dash_req("/api/projects?id=" + urllib.parse.quote(str(args["projectId"])), "DELETE")
    elif name == "add_service":
        res = dash_req("/api/services", "POST", args)
    elif name == "delete_service":
        import urllib.parse
        pid = urllib.parse.quote(str(args["projectId"]))
        sid = urllib.parse.quote(str(args["serviceId"]))
        res = dash_req(f"/api/services?projectId={pid}&serviceId={sid}", "DELETE")
    elif name == "deploy_service":
        res = dash_req("/api/services/deploy", "POST", args)
    elif name == "service_action":
        res = dash_req("/api/services/action", "POST", args)
    elif name == "trigger_n8n_webhook":
        wp = str(args.get("webhookPath", "")).lstrip("/")
        payload = args.get("payload") or {}
        req = urllib.request.Request(
            f"http://127.0.0.1:5678/n8n/webhook/{wp}",
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            res = {"status": resp.status, "body": resp.read().decode("utf-8", errors="replace")}
    else:
        raise ValueError(f"Unknown tool: {name}")
    return {"content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}]}

class Handler(BaseHTTPRequestHandler):
    def send_json(self, code: int, payload: dict):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.end_headers()
        self.wfile.write(body)

    def authorized(self) -> bool:
        auth = self.headers.get("Authorization", "")
        return bool(MCP_TOKEN) and auth == f"Bearer {MCP_TOKEN}"

    def do_GET(self):
        if self.path == "/mcp/health":
            return self.send_json(200, {"status": "ok", "protocol": "mcp-http-jsonrpc-2.0"})
        if not self.authorized():
            return self.send_json(401, {"error": "Unauthorized"})
        return self.send_json(200, {
            "name": MCP_SERVER_NAME,
            "version": "1.0.0",
            "transport": "streamable-http",
            "tools": [t["name"] for t in TOOLS],
        })

    def do_POST(self):
        if not self.authorized():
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
            return self.send_json(200, {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": MCP_SERVER_NAME, "version": "1.0.0"},
                },
            })
        if method == "notifications/initialized":
            self.send_response(204)
            self.end_headers()
            return
        if method == "ping":
            return self.send_json(200, {"jsonrpc": "2.0", "id": req_id, "result": {}})
        if method == "tools/list":
            return self.send_json(200, {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}})
        if method == "tools/call":
            try:
                result = call_tool(params.get("name", ""), params.get("arguments") or {})
                return self.send_json(200, {"jsonrpc": "2.0", "id": req_id, "result": result})
            except Exception as e:
                return self.send_json(200, {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"isError": True, "content": [{"type": "text", "text": str(e)}]},
                })

        return self.send_json(404, {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}})

    def log_message(self, *args):
        pass

if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", 8095), Handler).serve_forever()
