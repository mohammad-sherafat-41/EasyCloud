#!/usr/bin/env python3
import hmac
import json
import os
import re
import subprocess
import urllib.parse
import urllib.request
import uuid
import queue
import sys
from http.cookies import SimpleCookie
from integrations_db import initialize as initialize_integrations_db, add_integration, list_integrations, remove_integration, add_runner, list_runners, remove_runner, dispatch as dispatch_runner
from auth_db import initialize as initialize_auth_db, create_session, get_session, revoke_session, get_user_by_username, list_users, create_user, update_user, list_audit, audit, can
import agent_db
import agent_orchestrator
import llm_client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from service_modules import app_workspace, apps as app_service, automation as repo_automation, artifacts as service_artifacts, deploy_targets, git_sources, kubernetes as k8s, minicloud_workflows, object_storage, source_snapshots, store as service_store, workflows as workflow_service

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from integration_platform import registry as tool_registry
from integration_platform.adapters import AdapterError
from integration_platform.gateway import IntegrationGateway

_GATEWAY = None
_ERROR_STATUS = {
    "VALIDATION_ERROR": 400,
    "UNSUPPORTED_OPERATION": 400,
    "UNAUTHORIZED": 401,
    "FORBIDDEN": 403,
    "NOT_FOUND": 404,
    "RATE_LIMITED": 429,
    "DESTINATION_BLOCKED": 502,
    "UPSTREAM_ERROR": 502,
    "TIMEOUT": 504,
}


def _get_gateway() -> IntegrationGateway:
    global _GATEWAY
    if _GATEWAY is None:
        tool_registry.initialize()
        _GATEWAY = IntegrationGateway()
    return _GATEWAY

BASE_DIR = Path(
    os.environ.get("EASYCLOUD_DATA_DIR")
    or (str(Path(os.environ["DASHBOARD_DB_PATH"]).parent) if os.environ.get("DASHBOARD_DB_PATH") else "/opt/apps/server-dashboard")
)
GH_TOKEN_FILE = BASE_DIR / "github_token"
CACHE_FILE = BASE_DIR / "actions-cache.json"
REPOS_FILE = BASE_DIR / "repos-cache.json"
PROJECTS_FILE = BASE_DIR / "projects.json"
ARTIFACTS_DIR = BASE_DIR / "artifacts"
AI_ENV_FILE = Path("/opt/apps/ai-automation/.env")
AI_COMPOSE_DIR = Path("/opt/apps/ai-automation")
REPOS = [
    "example-org/sample-android-app",
    "example-org/sample-monorepo",
]

SAFE_NAME = re.compile(r"^[a-zA-Z0-9._-]+$")
SAFE_REPO = re.compile(r"^[a-zA-Z0-9._-]+/[a-zA-Z0-9._-]+$")

def cmd(command: str, timeout: int = 5) -> str:
    try:
        return subprocess.check_output(command, shell=True, text=True, stderr=subprocess.DEVNULL, timeout=timeout).strip()
    except Exception:
        return ""

def run_cmd(command: list[str], cwd: str | None = None, timeout: int = 180) -> tuple[int, str]:
    try:
        p = subprocess.run(command, cwd=cwd, text=True, capture_output=True, timeout=timeout)
        return p.returncode, (p.stdout + "\n" + p.stderr).strip()[-4000:]
    except Exception as e:
        return 1, str(e)

def read_ai_env() -> dict:
    env = {}
    if AI_ENV_FILE.exists():
        for line in AI_ENV_FILE.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.strip().startswith("#"):
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"')
    return env

def write_ai_env(env: dict) -> None:
    lines = [f"{k}={v}" for k, v in env.items()]
    AI_ENV_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.chmod(AI_ENV_FILE, 0o600)

def load_projects() -> list[dict]:
    if not PROJECTS_FILE.exists():
        return []
    try:
        return json.loads(PROJECTS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return []

def save_projects(projects: list[dict]) -> None:
    PROJECTS_FILE.write_text(json.dumps(projects, ensure_ascii=False, indent=2), encoding="utf-8")

def load_repos() -> list[dict]:
    if not REPOS_FILE.exists():
        return []
    try:
        return json.loads(REPOS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return []

def get_status():
    services = {}
    for svc in ["docker", "containerd", "nginx", "fail2ban", "server-dashboard"]:
        services[svc] = cmd(f"systemctl is-active {svc}") or "inactive"
    runner_svcs = cmd("systemctl list-units --type=service --all --no-legend 'actions.runner.*' | awk '{print $1, $3, $4}'")
    services["github-actions-runner"] = runner_svcs if runner_svcs else ("staged (unregistered)" if Path("/opt/actions-runner/config.sh").exists() else "not installed")

    docker_ps = []
    for line in cmd("docker ps -a --format '{{json .}}'").splitlines():
        try:
            docker_ps.append(json.loads(line))
        except Exception:
            pass

    k8s = {
        "overlay": bool(cmd("lsmod | grep -w overlay")),
        "br_netfilter": bool(cmd("lsmod | grep -w br_netfilter")),
        "ip_forward": cmd("sysctl -n net.ipv4.ip_forward") == "1",
        "containerd_systemd_cgroup": "SystemdCgroup = true" in cmd("grep -F 'SystemdCgroup = true' /etc/containerd/config.toml"),
        "k3s_installed": bool(cmd("which k3s kubelet")),
    }

    mem_lines = cmd("free -m | awk 'NR==2{print $2,$3,$4}'").split()
    disk_lines = cmd("df -h / | awk 'NR==2{print $2,$3,$4,$5}'").split()
    load = cmd("cut -d' ' -f1-3 /proc/loadavg")
    uptime = cmd("uptime -p")

    actions = {"updated_at": None, "source": "cache", "repos": {}}
    if CACHE_FILE.exists():
        try:
            actions = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
            actions["source"] = "cache"
        except Exception:
            pass

    return {
        "host": cmd("hostname"),
        "uptime": uptime,
        "load": load,
        "memory_mb": {"total": mem_lines[0], "used": mem_lines[1], "free": mem_lines[2]} if len(mem_lines) == 3 else {},
        "disk_root": {"size": disk_lines[0], "used": disk_lines[1], "avail": disk_lines[2], "pct": disk_lines[3]} if len(disk_lines) == 4 else {},
        "services": services,
        "k8s_readiness": k8s,
        "containers": docker_ps,
        "actions": actions,
    }

HTML = """<!doctype html>
<html lang="fa" dir="rtl" data-theme="cf-light">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>Easy Cloud</title>
<link rel="preconnect" href="https://cdn.jsdelivr.net" />
<link href="https://cdn.jsdelivr.net/gh/rastikerdar/vazirmatn@v33.003/Vazirmatn-font-face.css" rel="stylesheet" />
<link href="https://cdn.jsdelivr.net/gh/rastikerdar/shabnam-font@v5.0.1/dist/font-face.css" rel="stylesheet" />
<link href="https://cdn.jsdelivr.net/gh/rastikerdar/sahel-font@v3.4.0/dist/font-face.css" rel="stylesheet" />
<style>
  :root, html[data-theme="cf-light"] {
    --dash-font: "Vazirmatn", "Google Sans", "Inter", Tahoma, system-ui, sans-serif;
    --bg: #f3f6fb;
    --bg-glow: radial-gradient(circle at 12% 0%, rgba(26,115,232,.08), transparent 42%), radial-gradient(circle at 88% 10%, rgba(16,185,129,.06), transparent 36%);
    --sidebar-bg: rgba(255,255,255,.94);
    --topbar-bg: rgba(255,255,255,.88);
    --card-bg: #ffffff;
    --sub-bg: #f1f5f9;
    --border: #e2e8f0;
    --border-strong: #cbd5e1;
    --text: #0f172a;
    --muted: #64748b;
    --accent: #1a73e8;
    --accent-2: #4f46e5;
    --accent-hover: #1558b0;
    --accent-soft: rgba(26,115,232,.11);
    --link: #1a73e8;
    --ok: #15803d; --ok-bg: #dcfce7;
    --warn: #b45309; --warn-bg: #fef3c7;
    --err: #b91c1c; --err-bg: #fee2e2;
    --code-bg: #0f172a;
    --code-text: #e2e8f0;
    --shadow-sm: 0 1px 2px rgba(15,23,42,.05), 0 4px 16px rgba(15,23,42,.04);
    --shadow-bar: 0 1px 0 var(--border), 0 4px 12px rgba(15,23,42,.04);
    --sidebar-w: 264px;
  }
  html[data-theme="cf-dark"] {
    --bg: #0d1117;
    --bg-glow: radial-gradient(circle at 15% 0%, rgba(56,189,248,.09), transparent 40%), radial-gradient(circle at 85% 15%, rgba(99,102,241,.08), transparent 35%);
    --sidebar-bg: rgba(22,27,34,.95);
    --topbar-bg: rgba(22,27,34,.86);
    --card-bg: #161b22;
    --sub-bg: #21262d;
    --border: #30363d;
    --border-strong: #484f58;
    --text: #f0f6fc;
    --muted: #8b949e;
    --accent: #38bdf8;
    --accent-2: #6366f1;
    --accent-hover: #7dd3fc;
    --accent-soft: rgba(56,189,248,.14);
    --link: #58a6ff;
    --ok: #3fb950; --ok-bg: rgba(63,185,80,.15);
    --warn: #d29922; --warn-bg: rgba(210,153,34,.16);
    --err: #f85149; --err-bg: rgba(248,81,73,.16);
    --code-bg: #090c10;
    --code-text: #e6edf3;
    --shadow-sm: 0 2px 8px rgba(0,0,0,.35), inset 0 1px 0 rgba(255,255,255,.03);
    --shadow-bar: 0 1px 0 var(--border), 0 4px 16px rgba(0,0,0,.3);
  }
  html[data-theme="ocean"] {
    --bg: #090e1a;
    --bg-glow: radial-gradient(circle at 18% 0%, rgba(14,165,233,.14), transparent 45%), radial-gradient(circle at 82% 8%, rgba(168,85,247,.1), transparent 38%);
    --sidebar-bg: rgba(15,23,42,.95);
    --topbar-bg: rgba(15,23,42,.86);
    --card-bg: #131c31;
    --sub-bg: #1e293b;
    --border: #273552;
    --border-strong: #3b4f78;
    --text: #f1f5f9;
    --muted: #94a3b8;
    --accent: #38bdf8;
    --accent-2: #8b5cf6;
    --accent-hover: #7dd3fc;
    --accent-soft: rgba(56,189,248,.16);
    --link: #7dd3fc;
    --ok: #4ade80; --ok-bg: rgba(74,222,128,.14);
    --warn: #fbbf24; --warn-bg: rgba(251,191,36,.14);
    --err: #f87171; --err-bg: rgba(248,113,113,.14);
    --code-bg: #070b14;
    --code-text: #e2e8f0;
    --shadow-sm: 0 4px 14px rgba(0,0,0,.42), inset 0 1px 0 rgba(255,255,255,.04);
    --shadow-bar: 0 1px 0 var(--border), 0 4px 18px rgba(0,0,0,.35);
  }

  * { box-sizing: border-box; }
  html, body {
    margin:0; padding:0; background:var(--bg); background-image:var(--bg-glow); background-attachment:fixed;
    color:var(--text); font-family:var(--dash-font); min-height:100dvh; overflow-x:clip;
    font-size:13.5px; line-height:1.55; -webkit-font-smoothing:antialiased;
  }

  .app { display:flex; min-height:100dvh; align-items:stretch; }

  .sidebar {
    width:var(--sidebar-w); min-width:var(--sidebar-w); background:var(--sidebar-bg);
    backdrop-filter:blur(12px); -webkit-backdrop-filter:blur(12px);
    border-inline-end:1px solid var(--border); display:flex; flex-direction:column;
    position:sticky; top:0; align-self:flex-start; height:100dvh; max-height:100dvh; overflow-y:auto; z-index:40;
    transition: width .22s ease, min-width .22s ease, transform .22s ease;
  }
  .brand {
    padding:12px 16px; border-bottom:1px solid var(--border);
    display:flex; align-items:center; gap:11px; min-height:58px;
    position:sticky; top:0; z-index:2; background:var(--sidebar-bg); flex-shrink:0;
  }
  .brand-mark {
    width:34px; height:34px; border-radius:10px;
    background:linear-gradient(135deg, var(--accent) 0%, var(--accent-2) 100%);
    color:#fff; display:flex; align-items:center; justify-content:center;
    font-weight:800; font-size:13px; flex-shrink:0; letter-spacing:.5px;
    box-shadow:0 3px 10px rgba(26,115,232,.32);
  }
  .brand-title { font-size:15px; font-weight:700; line-height:1.2; color:var(--text); }
  .brand-sub { font-size:11px; color:var(--muted); margin-top:1px; }
  .nav { padding:10px; flex:1; }
  .nav-group { margin-bottom:4px; }
  .nav-section {
    font-size:10.5px; font-weight:700; color:var(--muted); text-transform:uppercase;
    padding:12px 12px 4px; letter-spacing:.6px;
  }
  .nav-item, .nav-parent {
    width:100%; display:flex; align-items:center; justify-content:space-between; gap:8px;
    padding:7px 12px; border-radius:10px; background:transparent; border:1px solid transparent;
    color:var(--text); font-family:inherit; font-size:13px; font-weight:500;
    cursor:pointer; text-align:start; transition:all .15s ease;
  }
  .nav-item:hover, .nav-parent:hover { background:var(--sub-bg); }
  .nav-item.active {
    background:var(--accent-soft); color:var(--accent); font-weight:600;
    border-color:rgba(56,189,248,.22);
  }
  .nav-left { display:flex; align-items:center; gap:10px; }
  .chev { font-size:10px; color:var(--muted); transition:transform .18s; }
  .nav-group.open > .nav-parent .chev { transform:rotate(180deg); }
  .submenu { display:none; padding-inline-start:14px; margin-top:3px; }
  .nav-group.open > .submenu { display:block; }
  .submenu .nav-item { font-size:12.5px; padding:6px 12px; border-radius:9px; }
  .sidebar-foot {
    padding:11px 16px; border-top:1px solid var(--border);
    font-size:11px; color:var(--muted); background:var(--sidebar-bg);
  }

  .main { flex:1; min-width:0; min-height:100dvh; display:flex; flex-direction:column; }
  .topbar {
    position:sticky; top:0; z-index:30; background:var(--topbar-bg);
    backdrop-filter:blur(12px); -webkit-backdrop-filter:blur(12px);
    box-shadow:var(--shadow-bar); padding:9px 22px; min-height:58px;
    display:flex; align-items:center; justify-content:space-between; gap:12px; flex-wrap:wrap;
  }
  .topbar-left { display:flex; align-items:center; gap:12px; min-width:0; }
  .menu-btn {
    display:inline-flex; align-items:center; justify-content:center;
    background:var(--sub-bg); border:1px solid var(--border); color:var(--text);
    border-radius:10px; width:36px; height:36px; padding:0; font-size:16px; cursor:pointer;
    transition:all .15s ease;
  }
  .menu-btn:hover { border-color:var(--accent); color:var(--accent); background:var(--accent-soft); }
  @media (min-width: 901px) {
    body.sb-collapsed .sidebar { width:0; min-width:0; overflow:hidden; border-inline-end:none; }
  }
  .breadcrumb { font-size:11px; color:var(--muted); }
  .page-title { margin:0; font-size:16px; font-weight:700; color:var(--text); letter-spacing:-.2px; }
  .gcp-search {
    flex:1; max-width:390px; min-width:170px; display:flex; align-items:center; gap:8px;
    background:var(--sub-bg); border:1px solid var(--border); border-radius:999px;
    padding:4px 14px; transition:all .18s ease;
  }
  .gcp-search:focus-within {
    background:var(--card-bg); border-color:var(--accent);
    box-shadow:0 0 0 3px var(--accent-soft);
  }
  .gcp-search input {
    border:none !important; background:transparent !important; box-shadow:none !important;
    width:100%; padding:4px 2px !important; min-height:28px !important;
    font-size:12.5px; color:var(--text); outline:none;
  }
  .topbar-right { display:flex; align-items:center; gap:7px; flex-wrap:wrap; }

  .content { padding:22px 26px; max-width:1420px; width:100%; margin:0 auto; }
  .panel { display:none; }
  .panel.active { display:block; animation:fadeIn .18s ease; }
  @keyframes fadeIn { from { opacity:0; transform:translateY(4px); } to { opacity:1; transform:none; } }

  .kpi-grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(195px,1fr)); gap:14px; margin-bottom:18px; }
  .kpi {
    background:var(--card-bg); border:1px solid var(--border); border-radius:14px;
    padding:16px 18px; box-shadow:var(--shadow-sm); position:relative; overflow:hidden;
    transition:transform .16s ease, border-color .16s ease;
  }
  .kpi::before {
    content:""; position:absolute; top:0; inset-inline:0; height:3px;
    background:linear-gradient(90deg, var(--accent), var(--accent-2)); opacity:.75;
  }
  .kpi:hover { transform:translateY(-2px); border-color:var(--accent); }
  .kpi-label { font-size:11.5px; font-weight:600; color:var(--muted); margin-bottom:6px; letter-spacing:.3px; }
  .kpi-val { font-size:22px; font-weight:700; color:var(--text); }
  .kpi-sub { font-size:11.5px; color:var(--muted); margin-top:4px; }

  .grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(330px,1fr)); gap:16px; margin-bottom:16px; }
  .card {
    background:var(--card-bg); border:1px solid var(--border); border-radius:14px;
    padding:20px 22px; margin-bottom:16px; box-shadow:var(--shadow-sm);
    transition:border-color .15s ease;
  }
  .card h2 {
    margin:0 0 16px; font-size:15px; font-weight:700; color:var(--text);
    display:flex; align-items:center; justify-content:space-between; gap:10px; flex-wrap:wrap;
    padding-bottom:12px; border-bottom:1px solid var(--border);
  }
  .card h3 { margin:16px 0 10px; font-size:12.5px; color:var(--muted); font-weight:600; }

  .chips { display:flex; flex-wrap:wrap; gap:8px; margin:8px 0 14px; }
  .chip {
    display:inline-flex; align-items:center; gap:6px;
    background:var(--sub-bg); border:1px solid var(--border); color:var(--text);
    border-radius:999px; padding:6px 14px; font-size:12px; font-weight:500;
    cursor:pointer; font-family:inherit; transition:all .15s ease; min-height:32px;
  }
  .chip:hover { background:var(--accent-soft); border-color:var(--accent); color:var(--accent); transform:translateY(-1px); }
  .chip.active {
    background:linear-gradient(135deg, var(--accent), var(--accent-2));
    border-color:transparent; color:#fff !important; font-weight:600;
    box-shadow:0 2px 8px rgba(26,115,232,.28);
  }

  .row { display:flex; flex-wrap:wrap; gap:10px; align-items:center; margin-bottom:12px; }
  input:not([type="checkbox"]):not([type="radio"]), select {
    background:var(--sub-bg); color:var(--text); border:1px solid var(--border);
    border-radius:10px; padding:8px 13px; min-height:38px; font-size:13px; font-family:inherit;
    transition:all .16s ease;
  }
  select {
    appearance:none; -webkit-appearance:none; padding-inline-end:32px; cursor:pointer;
    background-image:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='12' height='12' viewBox='0 0 24 24' fill='none' stroke='%238b949e' stroke-width='2.5' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpolyline points='6 9 12 15 18 9'%3E%3C/polyline%3E%3C/svg%3E");
    background-repeat:no-repeat; background-position:right 11px center;
  }
  html[dir="rtl"] select { background-position:left 11px center; }
  input:not([type="checkbox"]):not([type="radio"]):hover, select:hover { border-color:var(--border-strong); }
  input:not([type="checkbox"]):not([type="radio"]):focus, select:focus {
    outline:none; background:var(--card-bg); border-color:var(--accent);
    box-shadow:0 0 0 3px var(--accent-soft);
  }
  input::placeholder { color:var(--muted); opacity:.8; }

  input[type="checkbox"] {
    appearance:none; -webkit-appearance:none; position:relative;
    width:38px; height:22px; border-radius:999px; background:var(--sub-bg);
    border:1px solid var(--border-strong); cursor:pointer; transition:all .18s ease;
    vertical-align:middle; flex-shrink:0; margin:0;
  }
  input[type="checkbox"]::after {
    content:""; position:absolute; top:2px; left:2px; width:16px; height:16px;
    border-radius:50%; background:var(--muted); transition:transform .18s ease, background .18s ease;
  }
  input[type="checkbox"]:checked { background:var(--accent); border-color:var(--accent); }
  input[type="checkbox"]:checked::after { transform:translateX(16px); background:#fff; }

  button {
    display:inline-flex; align-items:center; justify-content:center; gap:6px;
    background:linear-gradient(135deg, var(--accent), var(--accent-2));
    border:1px solid transparent; color:#fff; cursor:pointer; font-weight:600;
    border-radius:10px; padding:8px 16px; min-height:38px; font-size:12.5px; font-family:inherit;
    box-shadow:0 2px 8px rgba(26,115,232,.22); transition:all .16s ease;
  }
  button:hover { transform:translateY(-1px); filter:brightness(1.06); box-shadow:0 4px 12px rgba(26,115,232,.32); }
  button:active { transform:translateY(0); }
  button.secondary {
    background:var(--sub-bg); border:1px solid var(--border); color:var(--text);
    box-shadow:none; font-weight:500;
  }
  button.secondary:hover { background:var(--accent-soft); border-color:var(--accent); color:var(--accent); box-shadow:none; }
  button.danger {
    background:linear-gradient(135deg, #ef4444, #dc2626); border-color:transparent; color:#fff;
    box-shadow:0 2px 8px rgba(220,38,38,.22);
  }
  button.sm { padding:5px 11px; min-height:30px; font-size:11.5px; border-radius:8px; }

  .table-wrap { width:100%; overflow-x:auto; -webkit-overflow-scrolling:touch; border:1px solid var(--border); border-radius:12px; background:var(--card-bg); }
  table { width:100%; border-collapse:collapse; font-size:12.5px; }
  th {
    color:var(--muted); font-weight:600; font-size:11px; background:var(--sub-bg);
    text-transform:uppercase; letter-spacing:.4px;
  }
  td, th { text-align:start; padding:10px 14px; border-bottom:1px solid var(--border); vertical-align:middle; }
  tbody tr { transition:background .12s ease; }
  tbody tr:hover { background:var(--accent-soft); }
  tr:last-child td { border-bottom:none; }
  .proj {
    border:1px solid var(--border); border-radius:12px; padding:16px;
    margin-bottom:12px; background:var(--sub-bg);
  }
  pre {
    background:var(--code-bg); color:var(--code-text); border:1px solid var(--border);
    padding:14px 16px; border-radius:10px; overflow:auto; max-height:320px; max-width:100%;
    font-size:12px; direction:ltr; text-align:left; white-space:pre-wrap; word-break:break-word;
    box-shadow:inset 0 2px 6px rgba(0,0,0,.22);
  }
  code { background:var(--sub-bg); border:1px solid var(--border); padding:2px 7px; border-radius:6px; font-size:11.5px; }
  a { color:var(--link); text-decoration:none; }
  a:hover { text-decoration:underline; }

  .badge { display:inline-flex; align-items:center; gap:5px; padding:3px 10px; border-radius:999px; font-size:11px; font-weight:600; }
  .badge-ok, .badge.ok { background:var(--ok-bg); color:var(--ok); }
  .badge-warn, .badge.warn { background:var(--warn-bg); color:var(--warn); }
  .badge-err, .badge.err { background:var(--err-bg); color:var(--err); }

  .backdrop { display:none; position:fixed; inset:0; background:rgba(0,0,0,.55); backdrop-filter:blur(4px); z-index:35; }
  .backdrop.show { display:block; }

  @media (max-width: 900px) {
    .sidebar { position:fixed; top:0; bottom:0; inset-inline-start:0; transform:translateX(100%); box-shadow:var(--shadow-sm); }
    html[dir="ltr"] .sidebar { transform:translateX(-100%); }
    .sidebar.open { transform:translateX(0) !important; }
    .gcp-search { order:3; max-width:100%; width:100%; }
    .content { padding:14px; }
    .topbar { padding:10px 14px; }
    .row { flex-direction:column; align-items:stretch; }
    .row input:not([type="checkbox"]), .row select, .row button { width:100% !important; max-width:100% !important; }
    td, th { padding:8px 10px; font-size:12px; white-space:nowrap; }
  }
  /* Command Palette (Ctrl+K), Toast Stack, Slide-Over Log Drawer & Interactive App Cards */
  .cmd-backdrop { display:none; position:fixed; inset:0; z-index:120; background:rgba(0,0,0,.55); backdrop-filter:blur(6px); align-items:flex-start; justify-content:center; padding-top:11vh; }
  .cmd-backdrop.open { display:flex; }
  .cmd-box { width:92%; max-width:580px; background:var(--card-bg); border:1px solid var(--border-strong); border-radius:16px; box-shadow:0 20px 50px rgba(0,0,0,.45); overflow:hidden; }
  .cmd-head { padding:12px 16px; border-bottom:1px solid var(--border); display:flex; align-items:center; gap:10px; }
  .cmd-head input { flex:1; border:none !important; background:transparent !important; box-shadow:none !important; font-size:14px; }
  .cmd-list { max-height:360px; overflow-y:auto; padding:8px; }
  .cmd-item { width:100%; display:flex; align-items:center; justify-content:space-between; padding:9px 12px; border-radius:10px; background:transparent; border:none; color:var(--text); box-shadow:none; font-weight:500; text-align:start; min-height:36px; }
  .cmd-item:hover { background:var(--accent-soft); color:var(--accent); transform:none; box-shadow:none; filter:none; }
  .toast-stack { position:fixed; bottom:18px; inset-inline-end:18px; z-index:130; display:flex; flex-direction:column; gap:8px; max-width:380px; }
  .toast { background:var(--card-bg); border:1px solid var(--border-strong); border-inline-start:4px solid var(--accent); border-radius:12px; padding:11px 14px; box-shadow:0 10px 28px rgba(0,0,0,.32); display:flex; align-items:center; justify-content:space-between; gap:10px; animation:fadeIn .16s ease; font-size:12.5px; }
  .toast.ok { border-inline-start-color:var(--ok); }
  .toast.err { border-inline-start-color:var(--err); }
  .drawer-backdrop { display:none; position:fixed; inset:0; z-index:115; background:rgba(0,0,0,.45); backdrop-filter:blur(3px); }
  .drawer-backdrop.open { display:block; }
  .log-drawer { position:fixed; top:0; bottom:0; inset-inline-end:-580px; width:94%; max-width:560px; z-index:116; background:var(--card-bg); border-inline-start:1px solid var(--border); box-shadow:-12px 0 36px rgba(0,0,0,.35); transition:inset-inline-end .22s ease; display:flex; flex-direction:column; }
  .log-drawer.open { inset-inline-end:0; }
  .log-drawer-head { padding:14px 18px; border-bottom:1px solid var(--border); display:flex; align-items:center; justify-content:space-between; gap:8px; }
  .log-drawer-body { padding:16px; overflow:auto; flex:1; }
  .app-cards-grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(240px,1fr)); gap:12px; margin-bottom:14px; }
  .app-card { background:var(--sub-bg); border:1px solid var(--border); border-radius:12px; padding:13px 15px; transition:all .15s ease; }
  .app-card:hover { border-color:var(--accent); transform:translateY(-2px); }
  .app-card.selected { border-color:var(--accent); box-shadow:0 0 0 2px var(--accent-soft); }
  .card-grid-home { display:grid; grid-template-columns:repeat(auto-fill,minmax(265px,1fr)); gap:16px; }
  .proj-home-card {
    background:var(--card-bg); border:1px solid var(--border); border-radius:16px;
    padding:18px; box-shadow:var(--shadow-sm); cursor:pointer; transition:all .18s ease;
    display:flex; flex-direction:column; justify-content:space-between; min-height:152px;
  }
  .proj-home-card:hover { border-color:var(--accent); transform:translateY(-3px); box-shadow:0 8px 24px rgba(26,115,232,.14); }
  .add-proj-card {
    border:2px dashed var(--accent); background:var(--accent-soft); align-items:center;
    justify-content:center; text-align:center; gap:8px; color:var(--accent);
  }
  .add-proj-card:hover { background:linear-gradient(135deg, var(--accent), var(--accent-2)); color:#fff; border-style:solid; }
  .env-card { border-top:4px solid var(--accent); }
  .env-card.env-dev { border-top-color:#3b82f6; }
  .env-card.env-test { border-top-color:#f59e0b; }
  .env-card.env-prod { border-top-color:#10b981; }
  .pulse-dot { width:9px; height:9px; border-radius:50%; display:inline-block; background:var(--muted); }
  .pulse-dot.live { background:#10b981; box-shadow:0 0 0 4px rgba(16,185,129,.22); }
  .gauge-bar { height:8px; border-radius:999px; background:var(--sub-bg); border:1px solid var(--border); overflow:hidden; margin:8px 0 12px; }
  .gauge-fill { height:100%; border-radius:999px; background:linear-gradient(90deg, var(--accent), #10b981); transition:width .25s ease; }
  .res-cards-grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(270px,1fr)); gap:16px; }
</style>
</head>
<body>
<div class="cmd-backdrop" id="cmdPalette" onclick="if(event.target===this)closeCmdPalette()">
  <div class="cmd-box">
    <div class="cmd-head">
      <span style="color:var(--accent);font-weight:700">⌘K</span>
      <input id="cmdInput" type="search" placeholder="جستجوی اپ، صفحه یا دستور سریع... (Esc برای بستن)" oninput="renderCmdList(this.value)" />
      <button class="secondary sm" onclick="closeCmdPalette()">Esc</button>
    </div>
    <div class="cmd-list" id="cmdList"></div>
  </div>
</div>
<div class="toast-stack" id="toastStack"></div>
<div class="drawer-backdrop" id="drawerBackdrop" onclick="closeLogDrawer()"></div>
<aside class="log-drawer" id="logDrawer">
  <div class="log-drawer-head">
    <strong id="logDrawerTitle">Output / Logs</strong>
    <div style="display:flex;gap:6px">
      <button class="secondary sm" onclick="navigator.clipboard?.writeText(document.getElementById('logDrawerPre').textContent);toast('کپی شد','ok')">Copy</button>
      <button class="secondary sm" onclick="closeLogDrawer()">✕</button>
    </div>
  </div>
  <div class="log-drawer-body"><pre id="logDrawerPre" style="max-height:none;height:100%;margin:0"></pre></div>
</aside>
<div id="authGate" style="display:flex;position:fixed;inset:0;z-index:100;background:var(--bg);align-items:center;justify-content:center;padding:16px">
  <div class="card" style="width:100%;max-width:400px;margin:0;padding:24px">
    <div style="display:flex;align-items:center;gap:10px;margin-bottom:14px">
      <div class="brand-mark">EC</div>
      <div>
        <div class="brand-title">Easy Cloud</div>
        <div class="brand-sub">EasyCloud · Account Access</div>
      </div>
    </div>
    <div class="chips" style="margin-bottom:14px">
      <button class="chip active" id="tabLogin" onclick="switchAuthTab('login')">ورود / Login</button>
      <button class="chip" id="tabRegister" onclick="switchAuthTab('register')">ثبت‌نام / Register</button>
      <button class="chip" id="tabForgot" onclick="switchAuthTab('forgot')">فراموشی رمز / Reset</button>
    </div>
    <div id="authLoginForm">
      <div class="row"><input id="alUser" dir="ltr" style="width:100%" placeholder="Username" /></div>
      <div class="row"><input id="alPass" type="password" dir="ltr" style="width:100%" placeholder="Password" onkeydown="if(event.key==='Enter')doLogin()" /></div>
      <button style="width:100%" onclick="doLogin()">Sign In</button>
    </div>
    <div id="authRegisterForm" style="display:none">
      <div class="row"><input id="arUser" dir="ltr" style="width:100%" placeholder="Username" /></div>
      <div class="row"><input id="arEmail" type="email" dir="ltr" style="width:100%" placeholder="Email (required)" required /></div>
      <div class="row"><input id="arMobile" type="tel" dir="ltr" style="width:100%" placeholder="Mobile (required, e.g. 09123456789)" required /></div>
      <div class="row"><input id="arPass" type="password" dir="ltr" style="width:100%" placeholder="Password (min 6 chars)" /></div>
      <button style="width:100%" onclick="doRegister()">Request Account (Pending Approval)</button>
    </div>
    <div id="authForgotForm" style="display:none">
      <div class="row"><input id="afUser" dir="ltr" style="width:100%" placeholder="Username" /></div>
      <button class="secondary" style="width:100%;margin-bottom:10px" onclick="doForgot()">Request Reset Token</button>
      <div class="row"><input id="afToken" dir="ltr" style="width:100%" placeholder="Reset Token (from admin / server log)" /></div>
      <div class="row"><input id="afNewPass" type="password" dir="ltr" style="width:100%" placeholder="New Password (min 6 chars)" /></div>
      <button style="width:100%" onclick="doResetPass()">Reset Password</button>
    </div>
    <pre id="authMsg" style="display:none;margin-top:12px"></pre>
  </div>
</div>
<div class="backdrop" id="backdrop" onclick="toggleSidebar(false)"></div>
<div class="app">
  <aside class="sidebar" id="sidebar">
    <div class="brand">
      <div class="brand-mark">EC</div>
      <div>
        <div class="brand-title">Easy Cloud</div>
        <div class="brand-sub">Cloud Console · EasyCloud</div>
      </div>
    </div>
    <nav class="nav">
      <div class="nav-group">
        <button class="nav-item active" data-panel="workspace" onclick="openPanel('workspace')">
          <span class="nav-left"><span>🧭</span><span data-i18n="navWorkspace">میز کار اپ (App Workspace)</span></span>
        </button>
      </div>
      <div class="nav-group">
        <button class="nav-item" data-panel="overview" onclick="openPanel('overview')">
          <span class="nav-left"><span>⌂</span><span data-i18n="navOverview">نمای کلی</span></span>
        </button>
      </div>

      <div class="nav-group open">
        <button class="nav-parent" onclick="toggleGroup(this)">
          <span class="nav-left"><span>▤</span><span data-i18n="navInfra">زیرساخت</span></span><span class="chev">▾</span>
        </button>
        <div class="submenu">
          <button class="nav-item" data-panel="infra-services" onclick="openPanel('infra-services')"><span data-i18n="navServices">منابع و سرویس‌ها</span></button>
          <button class="nav-item" data-panel="infra-docker" onclick="openPanel('infra-docker')"><span data-i18n="navDocker">کانتینرهای Docker</span></button>
          <button class="nav-item" data-panel="infra-k8s" onclick="openPanel('infra-k8s')"><span data-i18n="navK8s">آمادگی Kubernetes</span></button>
        </div>
      </div>

      <div class="nav-group open">
        <button class="nav-parent" onclick="toggleGroup(this)">
          <span class="nav-left"><span>⇄</span><span data-i18n="navCicd">پروژه‌ها و CI/CD</span></span><span class="chev">▾</span>
        </button>
        <div class="submenu">
          <button class="nav-item" data-panel="projects" onclick="openPanel('projects')"><span data-i18n="navProjects">پروژه‌ها و استقرار</span></button>
          <button class="nav-item" data-panel="passive" onclick="openPanel('passive')"><span data-i18n="navPassive">رانر دستی (Passive)</span></button>
          <button class="nav-item" data-panel="runners" onclick="openPanel('runners')"><span data-i18n="navRunners">رانرهای اکشن</span></button>
          <button class="nav-item" data-panel="workflows" onclick="openPanel('workflows')"><span data-i18n="navWorkflows">الگوهای آماده Workflow</span></button>
          <button class="nav-item" data-panel="actions" onclick="openPanel('actions')"><span data-i18n="navActions">وضعیت GitHub Actions</span></button>
          <button class="nav-item" data-panel="artifacts" onclick="openPanel('artifacts')"><span data-i18n="navArtifacts">فایل‌های APK و Draftها</span></button>
        </div>
      </div>

      <div class="nav-group open">
        <button class="nav-parent" onclick="toggleGroup(this)">
          <span class="nav-left"><span>✦</span><span data-i18n="navAi">هوش مصنوعی و اتوماسیون</span></span><span class="chev">▾</span>
        </button>
        <div class="submenu">
          <button class="nav-item" data-panel="ai-mcp" onclick="openPanel('ai-mcp')"><span data-i18n="navMcp">تنظیمات و کلید MCP</span></button>
          <button class="nav-item" data-panel="ai-github" onclick="openPanel('ai-github')"><span data-i18n="navGhApp">اتصال GitHub App</span></button>
          <button class="nav-item" data-panel="ai-n8n" onclick="openPanel('ai-n8n')"><span data-i18n="navN8n">مدیریت n8n</span></button>
        </div>
      </div>

      <div class="nav-group">
        <button class="nav-item" data-panel="users" onclick="openPanel('users')">
          <span class="nav-left"><span>♙</span><span data-i18n="navUsers">مدیریت کاربران و دسترسی‌ها</span></span>
        </button>
      </div>

      <div class="nav-group">
        <button class="nav-item" data-panel="prefs" onclick="openPanel('prefs')">
          <span class="nav-left"><span>⚙</span><span data-i18n="navPrefs">تنظیمات کاربری و پوسته</span></span>
        </button>
      </div>
    </nav>
    <div class="sidebar-foot" id="footHost">Host: EasyCloud</div>
  </aside>

  <div class="main">
    <header class="topbar">
      <div class="topbar-left">
        <button class="menu-btn" onclick="toggleSidebar()" aria-label="Menu">☰</button>
        <div>
          <div class="breadcrumb" id="meta">EasyCloud</div>
          <h1 class="page-title" id="pageTitle">نمای کلی</h1>
        </div>
      </div>
      <div class="gcp-search">
        <span style="color:var(--muted);font-size:13px">⌕</span>
        <input id="gcpNavSearch" type="search" placeholder="Search or press Ctrl+K..." oninput="filterGcpNav(this.value)" /><button class="secondary sm" style="min-height:24px;padding:2px 8px;border-radius:999px;font-size:11px" onclick="openCmdPalette()">⌘K</button>
      </div>
      <div class="topbar-right">
        <button class="chip active" id="modeSwitchBtn" onclick="toggleDashMode()">🧭 App Workspace</button>
        <button class="secondary sm" onclick="cycleTheme()" id="themeQuickBtn">◐</button>
        <button class="secondary sm" onclick="setLang(LANG==='fa'?'en':'fa')" id="langQuickBtn">EN</button>
        <span id="meBadge" class="badge badge-ok" style="display:none"></span>
        <button class="secondary sm" onclick="openAuthGate()" id="loginBtn">Account</button>
        <button class="secondary sm" onclick="doLogout()" id="logoutBtn" style="display:none">Logout</button>
        <a class="secondary sm" href="/docs/" target="_blank" style="padding:4px 10px;border:1px solid var(--border);border-radius:4px;font-size:11.5px;text-decoration:none">📖 Docs</a>
        <button class="secondary sm" onclick="refreshAll()">↻</button>
      </div>
    </header>

    <main class="content">
      <!-- OVERVIEW -->
      <section class="panel active" id="panel-workspace">
        <!-- Level 1: Projects Home (ONLY + Add Project card + Project Cards) -->
        <div id="wsLevelHome">
          <div class="row" style="justify-content:space-between;margin-bottom:14px">
            <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap">
              <strong style="font-size:16px">پروژه‌های من</strong>
              <input id="wsHomeSearch" type="search" placeholder="جستجوی سریع پروژه..." style="min-width:210px" oninput="renderWsHome()" />
            </div>
            <button class="secondary sm" onclick="loadWsAll()">↻ بروزرسانی</button>
          </div>
          <div class="card-grid-home" id="wsHomeGrid"></div>
        </div>

        <!-- Level 2: Create Project + Provider Auth Redirect -->
        <div id="wsLevelCreate" style="display:none">
          <div class="card">
            <h2>
              <span>+ ساخت پروژه جدید (انتخاب پرووایدر و مخزن)</span>
              <button class="secondary sm" onclick="showWsLevel('home')">← بازگشت به پروژه‌ها</button>
            </h2>
            <h3>۱. انتخاب پرووایدر منبع</h3>
            <div class="res-cards-grid" style="margin-bottom:14px">
              <div class="proj-home-card" id="provCard-github" onclick="selectWsProvider('github')" style="min-height:92px"><strong>🐙 GitHub</strong><span style="font-size:12px;color:var(--muted)">اتصال به مخازن گیت‌هاب</span></div>
              <div class="proj-home-card" id="provCard-gitlab" onclick="selectWsProvider('gitlab')" style="min-height:92px"><strong>🦊 GitLab</strong><span style="font-size:12px;color:var(--muted)">اتصال به مخازن گیت‌لب</span></div>
              <div class="proj-home-card" id="provCard-archive" onclick="selectWsProvider('archive')" style="min-height:92px"><strong>📦 فایل آرشیو (.zip / .tar.gz)</strong><span style="font-size:12px;color:var(--muted)">آپلود مستقیم بسته سورس</span></div>
              <div class="proj-home-card" id="provCard-docker" onclick="selectWsProvider('docker')" style="min-height:92px"><strong>🐳 Docker Image</strong><span style="font-size:12px;color:var(--muted)">استقرار مستقیم ایمیج آماده</span></div>
            </div>

            <!-- Auth Gate inside Create flow when provider needs authorization -->
            <div id="wsCreateAuthBox" class="card" style="display:none;background:var(--sub-bg)">
              <h3 style="margin-top:0">🔐 درخواست مجوز پرووایدر (<span id="wsAuthProvName">GitHub</span>)</h3>
              <p style="font-size:12.5px;color:var(--muted)">برای دسترسی به مخازن، ابتدا مجوز دسترسی را تایید کنید تا خودکار به لیست مخازن برگردید:</p>
              <div class="row">
                <input id="wsAuthTokInput" type="password" dir="ltr" style="flex:1;min-width:220px" placeholder="ghp_... or github_pat_..." />
                <button onclick="authorizeWsProvider()">تایید مجوز و ادامه →</button>
                <button class="secondary" onclick="openPanel('ai-github')">ساخت GitHub App یک‌کلیکی</button>
              </div>
            </div>

            <!-- Repo / Source Picker -->
            <div id="wsCreateSourceBox">
              <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:12px;margin-bottom:12px">
                <div>
                  <label for="wsNewProjName" style="display:block;font-size:12px;font-weight:600;margin-bottom:5px">نام پروژه</label>
                  <input id="wsNewProjName" dir="ltr" style="width:100%" placeholder="e.g. kids-app" />
                </div>
                <div>
                  <label id="wsNewProjSourceLbl" for="wsNewProjRepo" style="display:block;font-size:12px;font-weight:600;margin-bottom:5px">مخزن سورس (Repository)</label>
                  <select id="wsNewProjRepo" dir="ltr" style="width:100%"></select>
                  <input id="wsNewProjImg" dir="ltr" style="width:100%;display:none" placeholder="Docker image (e.g. nginx:alpine)" />
                  <input id="wsNewProjZip" type="file" accept=".zip,.tar.gz,.tgz" style="width:100%;display:none" />
                </div>
                <div>
                  <label for="wsNewProjFolder" style="display:block;font-size:12px;font-weight:600;margin-bottom:5px">مسیر پوشه در مخزن (Subfolder)</label>
                  <input id="wsNewProjFolder" dir="ltr" style="width:100%" value="." placeholder="مثلاً . یا apps/web" />
                </div>
              </div>
              <div style="margin-bottom:12px">
                <label style="display:block;font-size:12px;font-weight:600;margin-bottom:6px">فضای نام / محیط اجرا (Namespace)</label>
                <div class="chips" style="margin:0 0 8px 0">
                  <button type="button" class="chip active" id="nsChip-dev" onclick="selectWsNewEnv('dev')">توسعه (dev)</button>
                  <button type="button" class="chip" id="nsChip-test" onclick="selectWsNewEnv('test')">تست (test)</button>
                  <button type="button" class="chip" id="nsChip-prod" onclick="selectWsNewEnv('prod')">عملیات (prod)</button>
                  <button type="button" class="chip" id="nsChip-custom" onclick="selectWsNewEnv('custom')">سفارشی (Custom)</button>
                </div>
                <input id="wsNewProjCustomNs" dir="ltr" style="display:none;max-width:280px" placeholder="نام فضای نام سفارشی (e.g. staging)" />
              </div>
              <div style="font-size:12px;color:var(--muted);margin-bottom:10px">فضای نام انتخاب‌شده به‌عنوان محیط اصلی پروژه ثبت می‌شود و محیط‌های استاندارد <strong>توسعه (dev)</strong>، <strong>تست (test)</strong> و <strong>عملیات (prod)</strong> نیز در دسترس خواهند بود.</div>
              <button onclick="createFullProject()">✓ ساخت پروژه و ورود به محیط‌ها</button>
            </div>
          </div>
        </div>

        <!-- Level 3: Project View -> Environments (Dev, Test, Prod) -->
        <div id="wsLevelProject" style="display:none">
          <div class="card">
            <h2>
              <span>
                <button class="secondary sm" onclick="showWsLevel('home')">← پروژه‌ها</button>
                <strong id="wsCurProjTitle" style="margin-inline-start:8px">-</strong>
                <span class="badge" id="wsCurProjRepo" dir="ltr"></span>
              </span>
              <span class="chips" style="margin:0">
                <button class="secondary sm" onclick="syncCurrentProject()">↻ Sync</button>
                <button class="secondary sm" onclick="autoDetectCurrentProject()">✨ Auto-Detect</button>
                <button class="secondary sm" onclick="showWsLevel('resources', 'dev')">⚙ تنظیمات سریع</button>
              </span>
            </h2>
            <h3>منابع اجرایی سرویس (یک محیط را برای مدیریت دیسک، CPU و حافظه انتخاب کنید)</h3>
            <div class="res-cards-grid" id="wsEnvCardsGrid"></div>
          </div>
        </div>

        <!-- Level 4: Service Resource Management Cards (Disk, CPU, RAM, Domain, Actions) -->
        <div id="wsLevelResources" style="display:none">
          <div class="row" style="justify-content:space-between;margin-bottom:12px">
            <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
              <button class="secondary sm" onclick="showWsLevel('project')">← محیط‌ها</button>
              <strong id="wsResHeaderTitle" style="font-size:16px">-</strong>
              <span class="badge ok" id="wsResPodBadge">checking...</span>
            </div>
            <button class="secondary sm" onclick="refreshServiceResources()">↻ بروزرسانی زنده</button>
          </div>

          <div class="res-cards-grid">
            <!-- Disk (PVC) Card -->
            <div class="card">
              <h2><span>💾 دیسک و ذخیره‌سازی (PVC)</span><code id="resDiskVal">1Gi</code></h2>
              <div class="gauge-bar"><div class="gauge-fill" id="resDiskBar" style="width:35%"></div></div>
              <div class="chips">
                <button class="chip sm" onclick="setResField('resDiskInput','1Gi')">1Gi</button>
                <button class="chip sm" onclick="setResField('resDiskInput','2Gi')">2Gi</button>
                <button class="chip sm" onclick="setResField('resDiskInput','5Gi')">5Gi</button>
                <button class="chip sm" onclick="setResField('resDiskInput','10Gi')">10Gi</button>
              </div>
              <div class="row">
                <input id="resDiskInput" dir="ltr" value="1Gi" style="flex:1" />
                <button class="sm" onclick="applyK8sResources()">اعمال دیسک</button>
              </div>
            </div>

            <!-- CPU Card -->
            <div class="card">
              <h2><span>⚡ پردازنده (CPU)</span><code id="resCpuVal">- / 500m</code></h2>
              <div class="gauge-bar"><div class="gauge-fill" id="resCpuBar" style="width:25%"></div></div>
              <div class="chips">
                <button class="chip sm" onclick="setCpuPreset('50m','250m')">S (250m)</button>
                <button class="chip sm" onclick="setCpuPreset('100m','500m')">M (500m)</button>
                <button class="chip sm" onclick="setCpuPreset('250m','1000m')">L (1 Core)</button>
              </div>
              <div class="row">
                <input id="resCpuReq" dir="ltr" value="100m" style="width:90px" placeholder="Req" />
                <input id="resCpuLim" dir="ltr" value="500m" style="width:90px" placeholder="Limit" />
                <button class="sm" onclick="applyK8sResources()">اعمال CPU</button>
              </div>
            </div>

            <!-- Memory (RAM) Card -->
            <div class="card">
              <h2><span>🧠 حافظه (RAM)</span><code id="resMemVal">- / 512Mi</code></h2>
              <div class="gauge-bar"><div class="gauge-fill" id="resMemBar" style="width:30%"></div></div>
              <div class="chips">
                <button class="chip sm" onclick="setMemPreset('64Mi','256Mi')">S (256Mi)</button>
                <button class="chip sm" onclick="setMemPreset('128Mi','512Mi')">M (512Mi)</button>
                <button class="chip sm" onclick="setMemPreset('256Mi','1Gi')">L (1Gi)</button>
              </div>
              <div class="row">
                <input id="resMemReq" dir="ltr" value="128Mi" style="width:90px" placeholder="Req" />
                <input id="resMemLim" dir="ltr" value="512Mi" style="width:90px" placeholder="Limit" />
                <button class="sm" onclick="applyK8sResources()">اعمال RAM</button>
              </div>
            </div>

            <!-- Domain, Replicas & Network Card -->
            <div class="card">
              <h2><span>🌐 دامنه، شبکه و Replicas</span></h2>
              <div class="row">
                <input id="resDomainInput" dir="ltr" style="flex:1" placeholder="Domain (random or custom)" />
                <button class="secondary sm" onclick="genResRandomDomain()">🎲</button>
                <button class="secondary sm" onclick="copyResDomain()">📋</button>
              </div>
              <div class="row">
                <input id="resImageInput" dir="ltr" style="flex:1" value="nginx:alpine" placeholder="Image" />
                <input id="resPortInput" type="number" dir="ltr" style="width:80px" value="80" />
                <input id="resRepInput" type="number" dir="ltr" style="width:75px" value="1" min="0" max="20" />
              </div>
              <div class="row">
                <button onclick="deployEnvService()">▶ دپلوی / بروزرسانی سرویس</button>
              </div>
            </div>

            <!-- Actions, APK & Logs Card -->
            <div class="card">
              <h2><span>🚀 اکشن‌ها، APK و لاگ</span></h2>
              <div class="chips">
                <button class="chip" onclick="ctrlResSvc('logs')">📜 Logs</button>
                <button class="chip" onclick="ctrlResSvc('restart')">↺ Restart</button>
                <button class="chip" onclick="runResBuild('android-apk')">📱 Build APK</button>
                <button class="chip" onclick="runResBuild('docker-deploy')">🐳 Build Docker</button>
                <button class="danger sm" onclick="ctrlResSvc('delete')">🗑 Delete</button>
              </div>
              <div id="resApkLinks" style="font-size:12px"></div>
            </div>
          </div>
        </div>
      </section>

      <section class="panel" id="panel-overview">
        <div class="kpi-grid" id="kpis"></div>
        <div class="chips">
          <button class="chip active" onclick="openAppWizard()">✦ Create &amp; Deploy App Wizard</button>
          <button class="chip" onclick="openPanel('projects')">+ Add / Deploy Repo</button>
          <button class="chip" onclick="openPanel('runners')">⚡ Action Runners</button>
          <button class="chip" onclick="openPanel('workflows')">▤ Premade Workflows</button>
          <button class="chip" onclick="openPanel('artifacts')">↓ Download APKs</button>
          <button class="chip" onclick="openPanel('ai-mcp')">🔑 MCP Keys</button>
          <button class="chip" onclick="openPanel('prefs')">⚙ Theme & Font</button>
        </div>
        <div class="grid">
          <div class="card"><h2 data-i18n="navServices">منابع و سرویس‌ها</h2><div class="table-wrap"><table id="ovSvcs"></table></div></div>
          <div class="card"><h2 data-i18n="navDocker">کانتینرهای Docker</h2><div class="table-wrap"><table id="ovDocker"></table></div></div>
        </div>
        <div class="card"><h2 data-i18n="navActions">وضعیت GitHub Actions</h2><div class="table-wrap" id="ovActions"></div></div>
      </section>

      <!-- INFRA: SERVICES -->
      <section class="panel" id="panel-infra-services">
        <div class="grid">
          <div class="card"><h2 data-i18n="resCard">منابع سرور</h2><div class="table-wrap"><table id="sys"></table></div></div>
          <div class="card"><h2 data-i18n="svcsCard">سرویس‌های سیستمی</h2><div class="table-wrap"><table id="svcs"></table></div></div>
        </div>
      </section>

      <!-- INFRA: DOCKER -->
      <section class="panel" id="panel-infra-docker">
        <div class="card"><h2 data-i18n="navDocker">کانتینرهای Docker</h2><div class="table-wrap"><table id="docker"></table></div></div>
      </section>

      <!-- INFRA: K8S -->
      <section class="panel" id="panel-infra-k8s">
        <div class="card"><h2 data-i18n="navK8s">آمادگی کلاستر Kubernetes</h2><div class="table-wrap"><table id="k8s"></table></div></div>
        <div class="card">
          <h2>ساخت Manifest کلاستر Kubernetes (Monorepo Service → K8s Deployment/Service/Ingress)</h2>
          <div class="row">
            <select id="k8sProj" dir="ltr" style="min-width:220px"></select>
            <input id="k8sSvcName" dir="ltr" style="width:140px" value="web-admin" placeholder="service name" />
            <input id="k8sSubdir" dir="ltr" style="width:140px" value="apps/admin" placeholder="subfolder" />
            <input id="k8sImage" dir="ltr" style="width:210px" value="ghcr.io/mohammad-sherafat-41/app:latest" placeholder="image:tag" />
            <input id="k8sPort" dir="ltr" style="width:80px" value="3000" placeholder="port" />
            <input id="k8sDomain" dir="ltr" style="width:180px" placeholder="domain (optional)" />
            <button onclick="genK8sManifest()">Generate K8s YAML</button>
          </div>
          <pre id="k8sOut" style="display:none"></pre>
        </div>
      </section>

      <!-- CI/CD: PROJECTS -->
      <section class="panel" id="panel-projects">
        <div class="card" id="appWizardCard">
          <h2>
            <span>✦ Create &amp; Deploy App Wizard (6 Steps)</span>
            <button class="secondary sm" onclick="toggleWizardBody()">Show / Hide</button>
          </h2>
          <div id="appWizardBody">
            <div class="chips" id="wizStepTabs">
              <button class="chip active" onclick="setWizStep(1)">1. Git Org</button>
              <button class="chip" onclick="setWizStep(2)">2. Source</button>
              <button class="chip" onclick="setWizStep(3)">3. Domain &amp; Config</button>
              <button class="chip" onclick="setWizStep(4)">4. Target &amp; Storage</button>
              <button class="chip" onclick="setWizStep(5)">5. Workflows</button>
              <button class="chip" onclick="setWizStep(6)">6. Create &amp; Run</button>
            </div>

            <div class="wiz-step" id="wizStep1">
              <div class="row">
                <input id="wizOrg" dir="ltr" style="min-width:220px" value="mohammad-sherafat-41" placeholder="Git Org / Owner" />
                <button class="secondary sm" onclick="loadWizRepos()">↻ Refresh Repos</button>
                <button class="secondary sm" onclick="openPanel('ai-github')">Connect GitHub App / Token</button>
              </div>
              <div class="row"><button onclick="setWizStep(2)">Next: Source →</button></div>
            </div>

            <div class="wiz-step" id="wizStep2" style="display:none">
              <div class="chips">
                <button class="chip active" id="srcTabGit" onclick="setWizSource('git')">Git Repo</button>
                <button class="chip" id="srcTabDocker" onclick="setWizSource('docker_image')">Docker Image</button>
                <button class="chip" id="srcTabPkg" onclick="setWizSource('helm')">Package / Helm / YAML</button>
              </div>
              <div id="wizSrcGit">
                <div class="row">
                  <input type="search" dir="ltr" style="min-width:180px" placeholder="Search repo..." oninput="filterSelectOptions(this.value, 'wizRepoSel')" />
                  <select id="wizRepoSel" dir="ltr" style="min-width:260px;flex:1"></select>
                </div>
                <div class="row">
                  <input id="wizBranch" dir="ltr" style="width:140px" value="main" placeholder="Branch (main)" />
                  <input id="wizSubfolder" dir="ltr" style="flex:1" value="." placeholder="Folder (default: . root, or apps/api)" />
                </div>
              </div>
              <div id="wizSrcDocker" style="display:none">
                <div class="row">
                  <input id="wizImage" dir="ltr" style="flex:2" placeholder="Docker image (e.g. nginx or ghcr.io/org/app)" />
                  <input id="wizTag" dir="ltr" style="width:130px" value="latest" placeholder="Tag (latest)" />
                </div>
              </div>
              <div id="wizSrcPkg" style="display:none">
                <div class="row">
                  <select id="wizPkgKind" dir="ltr" style="width:160px">
                    <option value="helm">Helm Chart / OCI</option>
                    <option value="manifest">Kubernetes YAML</option>
                    <option value="compose">Docker Compose</option>
                  </select>
                  <input id="wizPkgRef" dir="ltr" style="flex:1" placeholder="Chart name / OCI ref / manifest URL" />
                </div>
              </div>
              <div class="row">
                <button class="secondary" onclick="setWizStep(1)">← Back</button>
                <button onclick="setWizStep(3)">Next: Domain &amp; Config →</button>
              </div>
            </div>

            <div class="wiz-step" id="wizStep3" style="display:none">
              <div class="row">
                <input id="wizAppName" dir="ltr" style="min-width:180px;flex:1" placeholder="App name (DNS slug, e.g. kids-api)" />
                <select id="wizTenant" dir="ltr" style="min-width:160px"></select>
                <input id="wizDomain" dir="ltr" style="min-width:220px;flex:1" placeholder="Custom domain (optional, e.g. api.example.ir)" />
              </div>
              <div class="row">
                <input id="wizPort" type="number" dir="ltr" style="width:110px" value="3000" placeholder="Port" />
                <input id="wizReplicas" type="number" dir="ltr" style="width:110px" value="1" placeholder="Replicas" />
                <input id="wizEnvText" dir="ltr" style="flex:1" placeholder="Env vars (KEY=VAL, comma separated)" />
                <input id="wizSecretText" type="password" dir="ltr" style="flex:1" placeholder="Repo Secret (KEY=VAL, saved to 0600 secrets.json)" />
              </div>
              <div class="row">
                <button class="secondary" onclick="setWizStep(2)">← Back</button>
                <button onclick="setWizStep(4)">Next: Target &amp; Storage →</button>
              </div>
            </div>

            <div class="wiz-step" id="wizStep4" style="display:none">
              <div class="row">
                <select id="wizTarget" dir="ltr" style="min-width:200px" onchange="toggleWizTargetFields()">
                  <option value="vm_compose">VM / Docker Compose (EasyCloud)</option>
                  <option value="k8s">Kubernetes Cluster (k8s / k3s)</option>
                </select>
                <input id="wizNamespace" dir="ltr" style="width:160px;display:none" value="default" placeholder="K8s Namespace" />
                <input id="wizDeployPath" dir="ltr" style="flex:1" placeholder="VM path (auto: /opt/projects/<app>)" />
                <input id="wizStorageSize" dir="ltr" style="width:150px" placeholder="Storage (e.g. 2Gi)" />
              </div>
              <div class="row">
                <button class="secondary" onclick="setWizStep(3)">← Back</button>
                <button onclick="setWizStep(5)">Next: Workflows →</button>
              </div>
            </div>

            <div class="wiz-step" id="wizStep5" style="display:none">
              <div class="row" style="font-size:12px;color:var(--muted)">Workflows are saved in Easy Cloud storage (not inside repos). Select workflows to attach &amp; run:</div>
              <div class="chips" id="wizWfList"></div>
              <div class="row">
                <label><input type="checkbox" id="wizRunOnDeploy" checked /> Run selected workflow(s) on create/deploy</label>
              </div>
              <div class="row">
                <button class="secondary" onclick="setWizStep(4)">← Back</button>
                <button onclick="setWizStep(6)">Next: Review &amp; Launch →</button>
              </div>
            </div>

            <div class="wiz-step" id="wizStep6" style="display:none">
              <div class="row">
                <button class="secondary" onclick="setWizStep(5)">← Back</button>
                <button class="secondary" onclick="submitAppWizard(true)">Preview Manifest</button>
                <button onclick="submitAppWizard(false)">✦ Create &amp; Run App</button>
              </div>
              <pre id="wizOut" style="display:none"></pre>
            </div>

            <h3>Deployed Apps (Wizard)</h3>
            <div class="table-wrap"><table id="wizAppsTable"></table></div>
          </div>
        </div>
        <div class="card">
          <h2 data-i18n="projTitle">مدیریت پروژه‌ها و استقرار از GitHub</h2>
          <div id="ghConnBanner" style="margin-bottom:12px;padding:10px 12px;border:1px solid var(--border);border-radius:8px;background:var(--sub-bg);font-size:12.5px">Checking GitHub connection...</div>
          <div class="chips">
            <button class="chip" onclick="quickProj('Eshghaye Sevomi','پلتفرم آموزشی عشقای سومی')">+ Eshghaye Sevomi</button>
            <button class="chip" onclick="quickProj('Hoosh Eghtesadi','سواد مالی کودکان')">+ Hoosh Eghtesadi</button>
            <button class="chip" onclick="quickProj('SLM Platform','مدیریت مدل و داشبورد')">+ SLM Platform</button>
            <button class="chip" onclick="quickProj('CIPSMS','سامانه پیامک')">+ CIPSMS</button>
          </div>
          <div class="row">
            <select id="newProjTenant" style="min-width:160px"></select>
            <input id="newProjName" placeholder="نام پروژه سفارشی" />
            <input id="newProjDesc" placeholder="توضیح کوتاه" />
            <button onclick="addProject()" data-i18n="addProj">+ ساخت پروژه</button>
          </div>
          <div class="row">
            <select id="projTenantFilter" style="min-width:160px" onchange="loadProjects()"></select>
            <input type="search" id="projSearch" style="min-width:220px;flex:1" placeholder="جستجو در پروژه‌ها / Filter projects..." oninput="filterProjectsList(this.value)" />
          </div>
          <div id="projects"></div>
          <pre id="deployLog" style="display:none"></pre>
        </div>
      </section>

      <!-- CI/CD: PASSIVE RUNNER -->
      <section class="panel" id="panel-passive">
        <div class="card">
          <h2 data-i18n="passiveTitle">رانر غیرفعال (اجرای دستی اکشن‌ها بدون نیاز به اتصال به GitHub)</h2>
          <p style="color:var(--muted);font-size:12.5px;margin-top:0">
            پروژه‌های داخل <code>/opt/projects/</code> را انتخاب کنید، با یک کلیک <strong>Sync</strong> یا اکشن دلخواه را اجرا کنید و لاگ کامل را ببینید.
          </p>
          <div class="row">
            <select id="prWorkdir" dir="ltr" style="min-width:260px;flex:1"></select>
            <select id="prAction" dir="ltr" onchange="document.getElementById('prCustomRow').style.display=this.value==='custom'?'flex':'none'">
              <option value="git-sync">git-sync (fetch + pull)</option>
              <option value="docker-deploy">docker-deploy (compose up --build)</option>
              <option value="k8s-deploy">k8s-deploy (kubectl apply -f k8s/)</option>
              <option value="docker-restart">docker-restart</option>
              <option value="node-build">node-build (install/test/build)</option>
              <option value="android-apk">android-apk (gradle assembleDebug)</option>
              <option value="custom">custom command</option>
            </select>
            <button onclick="runPassiveJob()">▶ Run Action</button>
            <button class="secondary" onclick="loadPassive()">↻ Refresh</button>
          </div>
          <div class="row" id="prCustomRow" style="display:none">
            <input id="prCustomCmd" dir="ltr" style="flex:1" placeholder="e.g. ls -la && docker compose ps" />
          </div>
          <h3>Workflowهای ذخیره‌شده در Easy Cloud و تنظیمات هر مخزن</h3>
          <div class="row">
            <button class="secondary sm" onclick="loadProjectWorkflows()">↻ Refresh Easy Cloud Workflows</button>
          </div>
          <div class="table-wrap"><table id="prWfTable"></table></div>
          <h3>تاریخچه اجراها (Recent Runs)</h3>
          <div class="table-wrap"><table id="prJobsTable"></table></div>
          <h3>خروجی / لاگ اجرا</h3>
          <pre id="prLogBox">Click "Logs" on any run to inspect output...</pre>
        </div>
      </section>

      <!-- CI/CD: RUNNERS -->
      <section class="panel" id="panel-runners">
        <div class="card">
          <h2 data-i18n="runnersTitle">مدیریت GitHub Actions Runner روی EasyCloud</h2>
          <div class="table-wrap"><table id="runnerStatusTable"></table></div>
          <h3>انتخاب سریع مخزن و ثبت Runner</h3>
          <div class="chips" id="runnerRepoChips"></div>
          <div class="row">
            <input type="search" dir="ltr" style="min-width:180px;max-width:240px" placeholder="Search repo..." oninput="filterSelectOptions(this.value, 'runRepoSel')" />
            <select id="runRepoSel" dir="ltr" style="min-width:240px;flex:1" onchange="document.getElementById('runRepoUrl').value=this.value"></select>
            <input id="runRepoUrl" dir="ltr" style="min-width:260px;flex:1" placeholder="https://github.com/owner/repo" />
          </div>
          <div class="row">
            <input id="runToken" dir="ltr" style="min-width:220px;flex:1" placeholder="Registration Token (from GitHub)" />
            <input id="runName" dir="ltr" style="width:140px" value="EasyCloud" />
            <input id="runLabels" dir="ltr" style="width:210px" value="self-hosted,linux,x64,EasyCloud" />
          </div>
          <div class="row">
            <input id="runProxy" dir="ltr" style="min-width:240px;flex:1" placeholder="Optional HTTPS Proxy" />
            <button class="secondary" onclick="saveRunnerProxy()">ذخیره Proxy</button>
            <button class="secondary" onclick="fetchRunnerToken()">دریافت خودکار Token</button>
            <button onclick="registerRunner()">ثبت و شروع Runner</button>
            <button class="secondary" onclick="runnerAct('check')">تست اتصال</button>
            <button class="secondary" onclick="runnerAct('start')">Start</button>
            <button class="secondary" onclick="runnerAct('restart')">Restart</button>
            <button class="secondary" onclick="runnerAct('stop')">Stop</button>
            <button class="secondary" onclick="runnerAct('status')">Status</button>
            <button class="secondary" onclick="runnerAct('logs')">Logs</button>
          </div>
          <pre id="runnerLog" style="display:none"></pre>
        </div>
      </section>

      <!-- CI/CD: WORKFLOWS -->
      <section class="panel" id="panel-workflows">
        <div class="card">
          <h2 data-i18n="wfTitle">الگوهای آماده Workflow (اجرا روی Merge پوشه مشخص)</h2>
          <div class="chips" id="wfTplChips"></div>
          <h3>انتخاب سریع پوشه (Folder Path)</h3>
          <div class="chips">
            <button class="chip" onclick="setWfFolder('apps/api')">apps/api</button>
            <button class="chip" onclick="setWfFolder('apps/admin')">apps/admin</button>
            <button class="chip" onclick="setWfFolder('apps/mobile')">apps/mobile</button>
            <button class="chip" onclick="setWfFolder('apps/android')">apps/android</button>
            <button class="chip" onclick="setWfFolder('apps/parent-portal')">apps/parent-portal</button>
            <button class="chip" onclick="setWfFolder('services/app')">services/app</button>
          </div>
          <div class="row">
            <select id="wfTplSel" onchange="renderWfTpl()"></select>
            <input id="wfFolder" value="apps/api" dir="ltr" oninput="renderWfTpl()" />
            <select id="wfBranch" dir="ltr" onchange="renderWfTpl()">
              <option value="main">main</option>
              <option value="staging">staging</option>
              <option value="prod">prod</option>
            </select>
            <select id="wfRunnerSel" onchange="renderWfTpl()">
              <option value="self-hosted">runs-on: self-hosted (EasyCloud)</option>
              <option value="${{ vars.RUNNER_OS || 'ubuntu-latest' }}">runs-on: vars.RUNNER_OS</option>
              <option value="ubuntu-latest">runs-on: ubuntu-latest</option>
            </select>
            <select id="wfTargetProj" dir="ltr" style="min-width:220px"></select>
            <button onclick="installWfToProj()">+ Save to Easy Cloud &amp; Attach</button>
            <button class="secondary" onclick="copyWfTpl()" data-i18n="copyYaml">کپی YAML</button>
            <button class="secondary" onclick="dlWfTpl()" data-i18n="dlYaml">دانلود .yml</button>
          </div>
          <pre id="wfInstallMsg" style="display:none"></pre>
          <pre id="wfPreview"></pre>
        </div>

        <div class="card">
          <h2>Workflowهای ذخیره‌شده در Easy Cloud Storage (خارج از مخزن)</h2>
          <div class="row">
            <button class="secondary sm" onclick="loadMcWorkflows()">↻ Refresh Storage</button>
          </div>
          <div class="table-wrap"><table id="mcWfStorageTable"></table></div>
        </div>

        <div class="card">
          <h2>تنظیمات و Secretهای مجزای هر مخزن (Per-Repo Config &amp; Secrets)</h2>
          <div class="row">
            <select id="wfCfgRepoSel" dir="ltr" style="min-width:260px;flex:1" onchange="loadRepoWorkflows()"></select>
            <button class="secondary sm" onclick="loadRepoWorkflows()">↻ Refresh Repo</button>
          </div>
          <h3>Workflowهای متصل به این مخزن (config.json)</h3>
          <div class="table-wrap"><table id="repoWfCfgTable"></table></div>
          <h3>Secretهای مجزای این مخزن (secrets.json - chmod 0600)</h3>
          <div class="row">
            <input id="repoSecKey" dir="ltr" style="min-width:180px" placeholder="SECRET_NAME (e.g. DEPLOY_TOKEN)" />
            <input id="repoSecVal" type="password" dir="ltr" style="min-width:220px;flex:1" placeholder="Secret value (never shown back)" />
            <button onclick="saveRepoSecret()">+ Save Secret</button>
          </div>
          <div class="table-wrap"><table id="repoSecretsTable"></table></div>
        </div>
      </section>

      <!-- CI/CD: ACTIONS -->
      <section class="panel" id="panel-actions">
        <div class="card"><h2 data-i18n="navActions">آخرین وضعیت GitHub Actions</h2><div class="table-wrap" id="actions"></div></div>
      </section>

      <!-- CI/CD: ARTIFACTS -->
      <section class="panel" id="panel-artifacts">
        <div class="card">
          <h2 data-i18n="artTitle">فایل‌های APK و Draftها (دانلود با دسترسی مجاز)</h2>
          <div class="table-wrap"><table id="localArtifacts"></table></div>
          <h3>GitHub Actions Artifacts & Releases</h3>
          <div class="table-wrap"><table id="ghArtifacts"></table></div>
        </div>
      </section>

      <!-- AI: MCP -->
      <section class="panel" id="panel-ai-mcp">
        <div class="card"><h2 data-i18n="mcpTitle">تنظیمات MCP Server و کلید دسترسی</h2><div class="table-wrap" id="mcpBox">...</div></div>
      </section>

      <!-- AI: GITHUB APP -->
      <section class="panel" id="panel-ai-github">
        <div class="card">
          <h2 data-i18n="ghAppTitle">ساخت و اتصال GitHub App (یک‌کلیکی)</h2>
          <p style="color:var(--muted);font-size:12.5px;margin-top:0">
            GitHub API اجازه ساخت خودکار App بدون تایید مرورگر را نمی‌دهد. با دکمه زیر، فرم رسمی GitHub با تمام دسترسی‌های مورد نیاز به‌صورت خودکار پر می‌شود و کافی است یک بار روی <strong>Create GitHub App</strong> کلیک کنید.
          </p>
          <form method="POST" action="https://github.com/settings/apps/new" target="_blank" id="ghManifestForm">
            <input type="hidden" name="manifest" id="ghManifestInput" />
            <div class="row">
              <input id="ghAppName" dir="ltr" value="easycloud-app" placeholder="App Name" oninput="buildGhManifest()" />
              <button type="submit">Create GitHub App on GitHub ↗</button>
            </div>
          </form>
          <h3>اتصال مستقیم با GitHub Token (Personal Access Token)</h3>
          <div class="row">
            <input id="ghPatInput" type="password" dir="ltr" style="min-width:260px;flex:1" placeholder="ghp_... or github_pat_..." />
            <button onclick="saveGhToken()">ذخیره و تست اتصال</button>
            <button class="secondary" onclick="syncGhRepos()">همگام‌سازی مخازن (Sync Repos)</button>
          </div>
          <pre id="ghConnLog" style="display:none"></pre>
          <h3>Preview Manifest (Permissions)</h3>
          <pre id="ghManifestPreview"></pre>
        </div>
      </section>

      <!-- AI: N8N -->
      <section class="panel" id="panel-ai-n8n">
        <div class="card"><h2 data-i18n="n8nTitle">مدیریت اتوماسیون n8n</h2><div class="table-wrap" id="n8nBox">...</div></div>
      </section>

      <!-- USERS & ROLES (RBAC) -->
      <section class="panel" id="panel-users">
        <div class="card">
          <h2 data-i18n="usersTitle">مدیریت کاربران و سطوح دسترسی (RBAC)</h2>
          <div class="row">
            <input id="uName" dir="ltr" style="width:160px" placeholder="username" />
            <input id="uPass" type="password" dir="ltr" style="width:180px" placeholder="password" />
            <select id="uRole">
              <option value="admin">admin (دسترسی کامل)</option>
              <option value="operator">operator (استقرار و اجرا)</option>
              <option value="viewer">viewer (فقط مشاهده)</option>
            </select>
            <button onclick="addUser()">+ افزودن کاربر</button>
          </div>
          <div class="table-wrap"><table id="usersTable"></table></div>
          <h3>ماتریس سطوح دسترسی (Roles Matrix)</h3>
          <div class="table-wrap"><table>
            <tr><th>نقش (Role)</th><th>مشاهده وضعیت و لاگ</th><th>Deploy / Restart / Workflows</th><th>مدیریت کاربران و کلیدها</th></tr>
            <tr><td><span class="badge badge-ok">admin</span></td><td>✓</td><td>✓</td><td>✓</td></tr>
            <tr><td><span class="badge badge-warn">operator</span></td><td>✓</td><td>✓</td><td>—</td></tr>
            <tr><td><span class="badge badge-err">viewer</span></td><td>✓</td><td>—</td><td>—</td></tr>
          </table></div>
          <pre id="usersLog" style="display:none"></pre>
        </div>
        <div class="card">
          <h2>مدیریت Tenantها و تخصیص کاربران (Tenant → Projects)</h2>
          <div class="row">
            <input id="tName" placeholder="Tenant Name (e.g. Sherafat Labs)" style="min-width:200px" />
            <button onclick="addTenant()">+ Create Tenant</button>
          </div>
          <div class="row">
            <select id="taUser" dir="ltr" style="min-width:150px"></select>
            <select id="taTenant" style="min-width:180px"></select>
            <button class="secondary" onclick="assignTenant('add')">Assign User</button>
            <button class="danger sm" onclick="assignTenant('remove')">Unassign</button>
          </div>
          <div class="table-wrap"><table id="tenantsTable"></table></div>
        </div>
      </section>

      <!-- USER PREFERENCES -->
      <section class="panel" id="panel-prefs">
        <div class="card">
          <h2 data-i18n="prefsTitle">تنظیمات کاربری، پوسته، زبان و فونت</h2>
          <h3 data-i18n="themeLabel">پوسته (Theme)</h3>
          <div class="chips" id="themeChips">
            <button class="chip" data-theme-btn="cf-light" onclick="setTheme('cf-light')">☀ GCP Light</button>
            <button class="chip" data-theme-btn="cf-dark" onclick="setTheme('cf-dark')">◐ GCP Dark</button>
            <button class="chip" data-theme-btn="ocean" onclick="setTheme('ocean')">☾ Ocean Dark</button>
          </div>
          <h3 data-i18n="langLabel">زبان و جهت صفحه</h3>
          <div class="chips" id="langChips">
            <button class="chip" data-lang-btn="fa" onclick="setLang('fa')">فارسی (RTL)</button>
            <button class="chip" data-lang-btn="en" onclick="setLang('en')">English (LTR)</button>
          </div>
          <h3 data-i18n="fontLabel">فونت فارسی</h3>
          <div class="chips" id="fontChips">
            <button class="chip" data-font-btn="Vazirmatn" onclick="setFont('Vazirmatn')">وزیرمتن (Vazirmatn)</button>
            <button class="chip" data-font-btn="Shabnam" onclick="setFont('Shabnam')">شبنم (Shabnam)</button>
            <button class="chip" data-font-btn="Sahel" onclick="setFont('Sahel')">ساحل (Sahel)</button>
            <button class="chip" data-font-btn="IRANSans" onclick="setFont('IRANSans')">ایران‌سنس (IRANSans)</button>
            <button class="chip" data-font-btn="Tahoma" onclick="setFont('Tahoma')">Tahoma</button>
            <button class="chip" data-font-btn="system-ui" onclick="setFont('system-ui')">System UI</button>
          </div>
          <h3 data-i18n="refreshLabel">بازه به‌روزرسانی خودکار وضعیت</h3>
          <div class="chips" id="refreshChips">
            <button class="chip" data-ref-btn="10000" onclick="setRefreshMs(10000)">10s</button>
            <button class="chip" data-ref-btn="15000" onclick="setRefreshMs(15000)">15s</button>
            <button class="chip" data-ref-btn="30000" onclick="setRefreshMs(30000)">30s</button>
            <button class="chip" data-ref-btn="0" onclick="setRefreshMs(0)">Manual</button>
          </div>
        </div>

        <div class="card">
          <h2>تنظیمات سرویس ایمیل امن (Outbound SMTP TLS)</h2>
          <div class="row">
            <input id="mailHost" dir="ltr" style="min-width:200px;flex:1" placeholder="SMTP Host (e.g. smtp.gmail.com)" />
            <input id="mailPort" type="number" dir="ltr" style="width:100px" value="587" placeholder="Port" />
            <select id="mailTls" dir="ltr" style="width:140px">
              <option value="starttls">STARTTLS (587)</option>
              <option value="ssl">SSL/TLS (465)</option>
            </select>
          </div>
          <div class="row">
            <input id="mailUser" dir="ltr" style="min-width:200px;flex:1" placeholder="SMTP Username" />
            <input id="mailPass" type="password" dir="ltr" style="min-width:200px;flex:1" placeholder="SMTP Password / App Password (leave blank to keep)" />
          </div>
          <div class="row">
            <input id="mailFrom" dir="ltr" style="min-width:200px;flex:1" placeholder="From (e.g. noreply@example.com)" />
            <input id="mailAdmin" dir="ltr" style="min-width:200px;flex:1" placeholder="Admin Alert Email (for pending user alerts)" />
          </div>
          <div class="row">
            <button onclick="saveMailSettings()">Save SMTP Settings</button>
            <input id="mailTestTo" dir="ltr" style="min-width:200px;flex:1" placeholder="Test recipient email" />
            <button class="secondary" onclick="sendTestMail()">Send Test Email</button>
          </div>
          <pre id="mailMsg" style="display:none"></pre>
        </div>
      </section>
    </main>
  </div>
</div>

<script>
const I18N = {
  fa: {
    navWorkspace: "میز کار اپ", navOverview: "نمای کلی", navInfra: "زیرساخت", navServices: "منابع و سرویس‌ها",
    navDocker: "کانتینرهای Docker", navK8s: "آمادگی Kubernetes",
    navCicd: "پروژه‌ها و CI/CD", navProjects: "پروژه‌ها و استقرار",
    navPassive: "رانر دستی (Passive)", navRunners: "رانرهای اکشن", navWorkflows: "الگوهای آماده Workflow",
    navActions: "وضعیت GitHub Actions", navArtifacts: "فایل‌های APK و Draftها",
    navAi: "هوش مصنوعی و اتوماسیون", navMcp: "تنظیمات و کلید MCP", navGhApp: "اتصال GitHub App", navN8n: "مدیریت n8n",
    navUsers: "مدیریت کاربران و دسترسی‌ها", navPrefs: "تنظیمات کاربری و پوسته",
    resCard: "منابع سرور", svcsCard: "سرویس‌های سیستمی",
    projTitle: "مدیریت پروژه‌ها و استقرار از GitHub", addProj: "+ ساخت پروژه",
    passiveTitle: "رانر غیرفعال (اجرای دستی اکشن‌ها بدون نیاز به اتصال به GitHub)",
    runnersTitle: "مدیریت GitHub Actions Runner روی EasyCloud",
    wfTitle: "الگوهای آماده Workflow (اجرا روی Merge پوشه مشخص)",
    copyYaml: "کپی YAML", dlYaml: "دانلود .yml",
    artTitle: "فایل‌های APK و Draftها (دانلود با دسترسی مجاز)",
    mcpTitle: "تنظیمات MCP Server و کلید دسترسی",
    ghAppTitle: "ساخت و اتصال GitHub App (یک‌کلیکی)",
    n8nTitle: "مدیریت اتوماسیون n8n",
    usersTitle: "مدیریت کاربران و سطوح دسترسی (RBAC)",
    prefsTitle: "تنظیمات کاربری، پوسته، زبان و فونت",
    themeLabel: "پوسته (Theme)", langLabel: "زبان و جهت صفحه",
    fontLabel: "فونت فارسی", refreshLabel: "بازه به‌روزرسانی خودکار وضعیت",
    noCont: "کانتینری در حال اجرا نیست",
  },
  en: {
    navWorkspace: "App Workspace", navOverview: "Overview", navInfra: "Infrastructure", navServices: "Resources & Services",
    navDocker: "Docker Containers", navK8s: "Kubernetes Readiness",
    navCicd: "Projects & CI/CD", navProjects: "Projects & Deploy",
    navPassive: "Passive Runner", navRunners: "Action Runners", navWorkflows: "Premade Workflows",
    navActions: "GitHub Actions Status", navArtifacts: "APKs & Drafts",
    navAi: "AI & Automation", navMcp: "MCP Server & Keys", navGhApp: "GitHub App", navN8n: "n8n Automation",
    navUsers: "Users & Access (RBAC)", navPrefs: "Preferences & Theme",
    resCard: "Server Resources", svcsCard: "System Services",
    projTitle: "Projects & GitHub Repository Deploy", addProj: "+ Add Project",
    passiveTitle: "Passive Action Runner (Local / Offline CI/CD)",
    runnersTitle: "GitHub Actions Runner Management (EasyCloud)",
    wfTitle: "Premade Workflows (Path-Filtered on Merge)",
    copyYaml: "Copy YAML", dlYaml: "Download .yml",
    artTitle: "APKs & Drafts (Authorized Download)",
    mcpTitle: "MCP Server Settings & Access Keys",
    ghAppTitle: "GitHub App Setup (1-Click Manifest)",
    n8nTitle: "n8n Workflow Automation",
    usersTitle: "Users & Access Control (RBAC)",
    prefsTitle: "User Preferences, Theme, Language & Font",
    themeLabel: "Theme", langLabel: "Language & Direction",
    fontLabel: "Font", refreshLabel: "Auto-Refresh Interval",
    noCont: "No containers running",
  }
};
const PANEL_TITLE_KEY = {
  "workspace":"navWorkspace","overview":"navOverview","infra-services":"navServices","infra-docker":"navDocker",
  "infra-k8s":"navK8s","projects":"navProjects","passive":"navPassive","runners":"navRunners",
  "workflows":"navWorkflows","actions":"navActions","artifacts":"navArtifacts",
  "ai-mcp":"navMcp","ai-github":"navGhApp","ai-n8n":"navN8n","users":"navUsers","prefs":"navPrefs"
};

let LANG = localStorage.getItem("dash_lang") || "fa";
let FONT = localStorage.getItem("dash_font") || "Vazirmatn";
let THEME = localStorage.getItem("dash_theme") || "cf-light";
let REFRESH_MS = Number(localStorage.getItem("dash_refresh_ms") ?? 15000);
let CURRENT_PANEL = localStorage.getItem("dash_panel") || "workspace";
let REFRESH_TIMER = null;
let AI_TOKEN = "";
let SHOW_TOKEN = false;
let WF_TPLS = {};
let ALL_REPOS = [];
function filterSelectOptions(query, selectId) {
  const sel = document.getElementById(selectId);
  if (!sel) return;
  const q = (query || "").trim().toLowerCase();
  const isUrl = selectId === "runRepoSel";
  const list = q ? ALL_REPOS.filter(x => x.repo.toLowerCase().includes(q)) : ALL_REPOS;
  sel.innerHTML = list.map(x =>
    isUrl
      ? `<option value="https://github.com/${x.repo}">${x.repo}</option>`
      : `<option value="${x.repo}">${x.repo} (${x.defaultBranch})</option>`
  ).join("");
  if (isUrl && list[0]) document.getElementById("runRepoUrl").value = "https://github.com/" + list[0].repo;
}

const badge = v => {
  if (v === true || v === "active" || v === "success" || v === "running") return `<span class="badge badge-ok">${v}</span>`;
  if (v === "failure" || v === "inactive" || v === false || v === "error") return `<span class="badge badge-err">${v}</span>`;
  return `<span class="badge badge-warn">${v ?? "-"}</span>`;
};

function toggleGroup(btn) { btn.parentElement.classList.toggle("open"); }
function toggleSidebar(force) {
  if (window.innerWidth > 900) {
    if (typeof force === "boolean") return;
    const collapsed = document.body.classList.toggle("sb-collapsed");
    localStorage.setItem("dash_sb_collapsed", collapsed ? "1" : "0");
    return;
  }
  const sb = document.getElementById("sidebar");
  const bd = document.getElementById("backdrop");
  const open = typeof force === "boolean" ? force : !sb.classList.contains("open");
  sb.classList.toggle("open", open);
  bd.classList.toggle("show", open);
}
if (localStorage.getItem("dash_sb_collapsed") === "1" && window.innerWidth > 900) {
  document.body.classList.add("sb-collapsed");
}
function openPanel(id) {
  CURRENT_PANEL = PANEL_TITLE_KEY[id] ? id : "overview";
  localStorage.setItem("dash_panel", CURRENT_PANEL);
  document.querySelectorAll(".panel").forEach(p => p.classList.toggle("active", p.id === "panel-" + CURRENT_PANEL));
  document.querySelectorAll(".nav-item").forEach(b => b.classList.toggle("active", b.dataset.panel === CURRENT_PANEL));
  document.getElementById("pageTitle").textContent = I18N[LANG][PANEL_TITLE_KEY[CURRENT_PANEL]] || "Easy Cloud";
  toggleSidebar(false);
  if (CURRENT_PANEL === "ai-mcp" || CURRENT_PANEL === "ai-n8n") loadAiSettings();
}

function applyPrefs() {
  document.documentElement.dataset.theme = THEME;
  document.documentElement.lang = LANG;
  document.documentElement.dir = LANG === "fa" ? "rtl" : "ltr";
  document.documentElement.style.setProperty("--dash-font", `"${FONT}", "Vazirmatn", Tahoma, system-ui, sans-serif`);
  document.getElementById("langQuickBtn").textContent = LANG === "fa" ? "EN" : "FA";
  document.getElementById("themeQuickBtn").textContent = THEME === "cf-light" ? "☀" : (THEME === "cf-dark" ? "◐" : "☾");
  document.querySelectorAll("[data-theme-btn]").forEach(b => b.classList.toggle("active", b.dataset.themeBtn === THEME));
  document.querySelectorAll("[data-lang-btn]").forEach(b => b.classList.toggle("active", b.dataset.langBtn === LANG));
  document.querySelectorAll("[data-font-btn]").forEach(b => b.classList.toggle("active", b.dataset.fontBtn === FONT));
  document.querySelectorAll("[data-ref-btn]").forEach(b => b.classList.toggle("active", Number(b.dataset.refBtn) === REFRESH_MS));
  const t = I18N[LANG];
  document.querySelectorAll("[data-i18n]").forEach(el => { if (t[el.dataset.i18n]) el.textContent = t[el.dataset.i18n]; });
  document.getElementById("pageTitle").textContent = t[PANEL_TITLE_KEY[CURRENT_PANEL]] || "Easy Cloud";
  if (REFRESH_TIMER) clearInterval(REFRESH_TIMER);
  if (REFRESH_MS > 0) REFRESH_TIMER = setInterval(loadStatus, REFRESH_MS);
}

function setTheme(v) { THEME = v; localStorage.setItem("dash_theme", v); applyPrefs(); }
function switchAuthTab(tab) {
  document.getElementById("authLoginForm").style.display = tab==="login"?"block":"none";
  document.getElementById("authRegisterForm").style.display = tab==="register"?"block":"none";
  document.getElementById("authForgotForm").style.display = tab==="forgot"?"block":"none";
  document.getElementById("tabLogin").classList.toggle("active", tab==="login");
  document.getElementById("tabRegister").classList.toggle("active", tab==="register");
  document.getElementById("tabForgot").classList.toggle("active", tab==="forgot");
}
function openAuthGate() { document.getElementById("authGate").style.display = "flex"; }
function closeAuthGate() { document.getElementById("authGate").style.display = "none"; }
function showAuthMsg(txt) { const el = document.getElementById("authMsg"); el.style.display="block"; el.textContent = txt; }
async function checkMe() {
  try {
    const r = await fetch("/api/auth/me");
    if (r.ok) {
      const d = await r.json();
      document.getElementById("meBadge").style.display = "inline-block";
      document.getElementById("meBadge").textContent = `${d.username} (${d.role})`;
      document.getElementById("logoutBtn").style.display = "inline-flex";
      document.getElementById("loginBtn").style.display = "none";
      closeAuthGate();
      refreshAll();
      return true;
    }
  } catch (e) {}
  document.getElementById("meBadge").style.display = "none";
  document.getElementById("logoutBtn").style.display = "none";
  document.getElementById("loginBtn").style.display = "inline-flex";
  openAuthGate();
  return false;
}
async function doLogin() {
  const r = await fetch("/api/auth/login", { method:"POST", headers:{"Content-Type":"application/json"}, body: JSON.stringify({username:document.getElementById("alUser").value.trim(), password:document.getElementById("alPass").value}) });
  const d = await r.json();
  if (r.ok) { checkMe(); showAuthMsg("Logged in!"); } else { showAuthMsg(d.error || "Login failed"); }
}
async function doRegister() {
  const username = document.getElementById("arUser").value.trim();
  const email = document.getElementById("arEmail").value.trim();
  const mobile = document.getElementById("arMobile").value.trim();
  const password = document.getElementById("arPass").value;
  if (!username || !email || !mobile || password.length < 6) {
    showAuthMsg("Username, email, mobile, and password (min 6 chars) are required.");
    return;
  }
  const r = await fetch("/api/auth/register", { method:"POST", headers:{"Content-Type":"application/json"}, body: JSON.stringify({username, email, mobile, password}) });
  const d = await r.json();
  if (r.ok) {
    showAuthMsg(d.message || "Account registered and pending admin approval.");
    document.getElementById("arPass").value = "";
  } else {
    showAuthMsg(d.error || "Register failed");
  }
}
async function doForgot() {
  const r = await fetch("/api/auth/forgot", { method:"POST", headers:{"Content-Type":"application/json"}, body: JSON.stringify({username:document.getElementById("afUser").value.trim()}) });
  showAuthMsg(JSON.stringify(await r.json(), null, 2));
}
async function doResetPass() {
  const r = await fetch("/api/auth/reset", { method:"POST", headers:{"Content-Type":"application/json"}, body: JSON.stringify({token:document.getElementById("afToken").value.trim(), password:document.getElementById("afNewPass").value}) });
  showAuthMsg(JSON.stringify(await r.json(), null, 2));
}
async function doLogout() {
  await fetch("/api/auth/logout", { method:"POST" });
  document.getElementById("meBadge").style.display = "none";
  document.getElementById("logoutBtn").style.display = "none";
}
applyPrefs();
function cycleTheme() {
  const order = ["cf-dark", "cf-light", "ocean"];
  setTheme(order[(order.indexOf(THEME) + 1) % order.length]);
}
function setLang(v) { LANG = v; localStorage.setItem("dash_lang", v); applyPrefs(); loadStatus(); loadProjects(); }
function setFont(v) { FONT = v; localStorage.setItem("dash_font", v); applyPrefs(); }
function setRefreshMs(ms) { REFRESH_MS = ms; localStorage.setItem("dash_refresh_ms", String(ms)); applyPrefs(); }

async function loadStatus() {
  const r = await fetch("/api/status");
  const d = await r.json();
  document.getElementById("meta").textContent = `${d.host} · ${d.uptime} · Load ${d.load}`;
  document.getElementById("footHost").textContent = `${d.host} · Load ${d.load}`;
  const svcEntries = Object.entries(d.services || {});
  const onlineCount = svcEntries.filter(([,v]) => v === "active").length;
  const k8sReady = d.k8s_readiness ? Object.entries(d.k8s_readiness).filter(([k,v]) => k !== "k3s_installed" && v).length : 0;
  document.getElementById("kpis").innerHTML = `
    <div class="kpi"><div class="kpi-label">RAM</div><div class="kpi-val">${d.memory_mb.used || "-"} MB</div><div class="kpi-sub">/ ${d.memory_mb.total || "-"} MB</div></div>
    <div class="kpi"><div class="kpi-label">Disk /</div><div class="kpi-val">${d.disk_root.pct || "-"}</div><div class="kpi-sub">${d.disk_root.used || "-"} / ${d.disk_root.size || "-"}</div></div>
    <div class="kpi"><div class="kpi-label">Services</div><div class="kpi-val">${onlineCount} / ${svcEntries.length}</div><div class="kpi-sub">Active systemd</div></div>
    <div class="kpi"><div class="kpi-label">Docker</div><div class="kpi-val">${(d.containers||[]).length}</div><div class="kpi-sub">Containers</div></div>
    <div class="kpi"><div class="kpi-label">K8s Prep</div><div class="kpi-val">${k8sReady} / 4</div><div class="kpi-sub">Kernel & cgroup</div></div>
  `;
  document.getElementById("sys").innerHTML = `
    <tr><td>RAM</td><td>${d.memory_mb.used || "-"} / ${d.memory_mb.total || "-"} MB</td></tr>
    <tr><td>Disk /</td><td>${d.disk_root.used || "-"} / ${d.disk_root.size || "-"} (${d.disk_root.pct || "-"})</td></tr>
    <tr><td>Load</td><td dir="ltr">${d.load || "-"}</td></tr>
    <tr><td>Uptime</td><td>${d.uptime || "-"}</td></tr>`;
  const svcRows = svcEntries.map(([k,v]) => `<tr><td dir="ltr">${k}</td><td>${badge(v)}</td></tr>`).join("");
  document.getElementById("svcs").innerHTML = svcRows;
  document.getElementById("ovSvcs").innerHTML = svcRows;
  document.getElementById("k8s").innerHTML = Object.entries(d.k8s_readiness || {}).map(([k,v]) => `<tr><td dir="ltr">${k}</td><td>${badge(v)}</td></tr>`).join("");
  const dockerHtml = (d.containers || []).length
    ? "<tr><th>Name</th><th>Image</th><th>Status</th><th>Ports</th></tr>" + d.containers.map(c =>
        `<tr><td dir="ltr">${c.Names}</td><td dir="ltr">${c.Image}</td><td>${badge(c.State)} ${c.Status}</td><td dir="ltr">${c.Ports||"-"}</td></tr>`
      ).join("")
    : `<tr><td>${I18N[LANG].noCont}</td></tr>`;
  document.getElementById("docker").innerHTML = dockerHtml;
  document.getElementById("ovDocker").innerHTML = dockerHtml;
  const actionsHtml = Object.entries((d.actions || {}).repos || {}).map(([repo, runs]) =>
    `<h3 dir="ltr">${repo}</h3><table><tr><th>Workflow</th><th>Branch</th><th>Status</th><th>Conclusion</th></tr>` +
    (runs || []).map(x => `<tr><td dir="ltr"><a href="${x.url||"#"}" target="_blank">${x.name}</a></td><td dir="ltr">${x.headBranch||"-"}</td><td>${badge(x.status)}</td><td>${badge(x.conclusion)}</td></tr>`).join("") + "</table>"
  ).join("");
  document.getElementById("actions").innerHTML = actionsHtml;
  document.getElementById("ovActions").innerHTML = actionsHtml;
}

async function loadProjects() {
  const r = await fetch("/api/projects");
  const d = await r.json();
  const repos = d.repos || [];
  ALL_REPOS = repos;
  const opts = repos.map(x => `<option value="${x.repo}">${x.repo} (${x.defaultBranch})</option>`).join("");
  const rSel = document.getElementById("runRepoSel");
  if (rSel) {
    rSel.innerHTML = repos.map(x => `<option value="https://github.com/${x.repo}">${x.repo}</option>`).join("");
    if (!document.getElementById("runRepoUrl").value && repos[0]) document.getElementById("runRepoUrl").value = "https://github.com/" + repos[0].repo;
  }
  const rChips = document.getElementById("runnerRepoChips");
  if (rChips) {
    rChips.innerHTML = repos.slice(0, 6).map(x => `<button class="chip" onclick="document.getElementById('runRepoUrl').value='https://github.com/${x.repo}';document.getElementById('runRepoSel').value='https://github.com/${x.repo}'">${x.repo.split('/')[1]}</button>`).join("");
  }
  const tf = Number((document.getElementById("projTenantFilter") || {}).value || 0);
  const filteredProjs = tf ? (d.projects || []).filter(p => Number(p.tenant_id || 1) === tf) : (d.projects || []);
  document.getElementById("projects").innerHTML = filteredProjs.map(p => `
    <div class="proj">
      <div class="row" style="justify-content:space-between">
        <div><span class="badge badge-warn">T#${p.tenant_id||1}</span> <strong>${p.name}</strong> <span style="color:var(--muted);font-size:12px">${p.description||""}</span></div>
        <button class="danger sm" onclick="delProject('${p.id}')">حذف پروژه</button>
      </div>
      <div class="row">
        <select id="svcNamePreset-${p.id}" onchange="document.getElementById('svcName-${p.id}').value=this.value">
          <option value="api">api</option><option value="web">web</option><option value="admin">admin</option><option value="worker">worker</option><option value="monorepo">monorepo</option>
        </select>
        <input id="svcName-${p.id}" value="api" style="width:100px" />
        <input type="search" dir="ltr" style="width:160px" placeholder="Search repo..." oninput="filterSelectOptions(this.value, 'svcRepo-${p.id}')" />
        <select id="svcRepo-${p.id}" style="max-width:260px" dir="ltr">${opts}</select>
        <select id="svcBranch-${p.id}" dir="ltr"><option value="main">main</option><option value="staging">staging</option><option value="prod">prod</option></select>
        <select id="svcPort-${p.id}" dir="ltr"><option value="3000">3000</option><option value="3001">3001</option><option value="3002">3002</option><option value="8080">8080</option><option value="4000">4000</option></select>
        <input id="svcSubdir-${p.id}" dir="ltr" style="width:140px" placeholder="subfolder (apps/api)" />
        <input id="svcDomain-${p.id}" dir="ltr" style="width:170px" placeholder="domain (optional)" />
        <button onclick="addService('${p.id}')">+ افزودن</button>
      </div>
      <div class="table-wrap"><table>
        <tr><th>سرویس</th><th>Repository</th><th>Branch</th><th>Status</th><th>Actions</th></tr>
        ${(p.services||[]).map(s => `
          <tr>
            <td><strong>${s.name}</strong> (:${s.port||"-"})</td>
            <td dir="ltr">${s.repo}</td>
            <td dir="ltr">${s.branch}</td>
            <td>${badge(s.lastStatus || "ready")}</td>
            <td>
              <button class="sm" onclick="deploySvc('${p.id}','${s.id}')">Deploy</button>
              <button class="secondary sm" onclick="svcAct('${p.id}','${s.id}','restart')">Restart</button>
              <button class="secondary sm" onclick="svcAct('${p.id}','${s.id}','stop')">Stop</button>
              <button class="secondary sm" onclick="svcAct('${p.id}','${s.id}','logs')">Logs</button>
              <button class="danger sm" onclick="delSvc('${p.id}','${s.id}')">حذف</button>
            </td>
          </tr>
        `).join("")}
      </table></div>
    </div>
  `).join("");
}

function filterProjectsList(q) {
  const s = (q || "").trim().toLowerCase();
  document.querySelectorAll("#projects .proj").forEach(el => {
    el.style.display = !s || el.textContent.toLowerCase().includes(s) ? "" : "none";
  });
}
async function quickProj(name, description) {
  const tenant_id = Number((document.getElementById("newProjTenant") || {}).value || 1);
  await fetch("/api/projects", { method:"POST", headers:{"Content-Type":"application/json"}, body: JSON.stringify({name, description, tenant_id}) });
  loadProjects();
}
async function addProject() {
  const name = document.getElementById("newProjName").value.trim();
  const description = document.getElementById("newProjDesc").value.trim();
  if (!name) return;
  await fetch("/api/projects", { method:"POST", headers:{"Content-Type":"application/json"}, body: JSON.stringify({name, description}) });
  document.getElementById("newProjName").value = "";
  document.getElementById("newProjDesc").value = "";
  loadProjects();
}
async function delProject(id) { await fetch("/api/projects?id=" + encodeURIComponent(id), { method:"DELETE" }); loadProjects(); }
async function addService(pid) {
  const name = document.getElementById("svcName-"+pid).value.trim() || "api";
  const repo = document.getElementById("svcRepo-"+pid).value;
  const branch = document.getElementById("svcBranch-"+pid).value || "main";
  const port = document.getElementById("svcPort-"+pid).value || "3000";
  const domain = ((document.getElementById("svcDomain-"+pid) || {}).value || "").trim();
  const subdir = ((document.getElementById("svcSubdir-"+pid) || {}).value || "").trim();
  if (!repo) return;
  await fetch("/api/services", { method:"POST", headers:{"Content-Type":"application/json"}, body: JSON.stringify({projectId:pid, name, repo, branch, port, domain, subdir}) });
  loadProjects();
}
async function delSvc(pid, sid) { await fetch(`/api/services?projectId=${encodeURIComponent(pid)}&serviceId=${encodeURIComponent(sid)}`, { method:"DELETE" }); loadProjects(); }
function showLog(txt) { const el = document.getElementById("deployLog"); el.style.display = "block"; el.textContent = txt; }
async function deploySvc(pid, sid) {
  showLog("Deploying...");
  const r = await fetch("/api/services/deploy", { method:"POST", headers:{"Content-Type":"application/json"}, body: JSON.stringify({projectId:pid, serviceId:sid}) });
  const d = await r.json(); showLog(d.output || JSON.stringify(d, null, 2)); loadProjects(); loadStatus();
}
async function svcAct(pid, sid, action) {
  showLog(`Running ${action}...`);
  const r = await fetch("/api/services/action", { method:"POST", headers:{"Content-Type":"application/json"}, body: JSON.stringify({projectId:pid, serviceId:sid, action}) });
  const d = await r.json(); showLog(d.output || JSON.stringify(d, null, 2)); loadStatus();
}

async function loadArtifacts() {
  const r = await fetch("/api/artifacts");
  const d = await r.json();
  const fmtSize = b => b > 1048576 ? (b/1048576).toFixed(1)+" MB" : (b > 1024 ? (b/1024).toFixed(1)+" KB" : b+" B");
  document.getElementById("localArtifacts").innerHTML = (d.local || []).length
    ? "<tr><th>File</th><th>Size</th><th>Actions</th></tr>" + d.local.map(f =>
        `<tr><td dir="ltr">${f.name}</td><td>${fmtSize(f.size)}</td><td><a href="/api/artifacts/download?file=${encodeURIComponent(f.name)}"><button class="sm">Download</button></a> <button class="danger sm" onclick="delArt('${f.name}')">حذف</button></td></tr>`
      ).join("")
    : "<tr><td>-</td></tr>";
  document.getElementById("ghArtifacts").innerHTML = (d.github || []).length
    ? "<tr><th>Repository</th><th>Name</th><th>Size</th><th>Link</th></tr>" + d.github.map(g =>
        `<tr><td dir="ltr">${g.repo}</td><td dir="ltr">${g.name}</td><td>${g.size_bytes ? fmtSize(g.size_bytes) : "-"}</td><td><a href="${g.run_url}" target="_blank">GitHub</a></td></tr>`
      ).join("")
    : "<tr><td>-</td></tr>";
}
async function delArt(name) { await fetch("/api/artifacts?file=" + encodeURIComponent(name), { method:"DELETE" }); loadArtifacts(); }

async function loadAiSettings() {
  let d;
  try {
    const ctl = new AbortController();
    const timer = setTimeout(() => ctl.abort(), 10000);
    const r = await fetch("/api/ai-settings", { signal: ctl.signal });
    clearTimeout(timer);
    if (!r.ok) throw new Error("HTTP " + r.status);
    d = await r.json();
  } catch (e) {
    document.getElementById("mcpBox").innerHTML = `<p>بارگذاری تنظیمات MCP ناموفق بود (${e.message}).</p><button class="secondary sm" onclick="loadAiSettings()">تلاش دوباره</button>`;
    return;
  }
  AI_TOKEN = d.mcp_api_token || "";
  const masked = AI_TOKEN ? AI_TOKEN.slice(0,8) + "••••••••••••••••" + AI_TOKEN.slice(-6) : "-";
  const cfg = JSON.stringify({
    mcpServers: { "EasyCloud": { url: d.mcp_url, headers: { Authorization: "Bearer " + (SHOW_TOKEN ? AI_TOKEN : "&lt;YOUR_MCP_TOKEN&gt;") } } }
  }, null, 2);
  document.getElementById("mcpBox").innerHTML = `
    <table>
      <tr><td>Status</td><td>${badge(d.mcp_status)}</td></tr>
      <tr><td>Endpoint</td><td dir="ltr"><code>${d.mcp_url}</code></td></tr>
      <tr><td>Bearer Token</td><td dir="ltr">
        <code>${SHOW_TOKEN ? AI_TOKEN : masked}</code>
        <button class="secondary sm" onclick="SHOW_TOKEN=!SHOW_TOKEN;loadAiSettings()">${SHOW_TOKEN ? "مخفی" : "نمایش"}</button>
        <button class="secondary sm" onclick="navigator.clipboard?.writeText(AI_TOKEN)">کپی</button>
        <button class="danger sm" onclick="rotateMcpToken()">ساخت کلید جدید</button>
      </td></tr>
    </table>
    <h3>Claude / Gemini / Cursor / Antigravity Config</h3>
    <pre>${cfg}</pre>`;
  document.getElementById("n8nBox").innerHTML = `
    <table>
      <tr><td>Status</td><td>${badge(d.n8n_status)}</td></tr>
      <tr><td>URL</td><td dir="ltr"><a href="${d.n8n_url}" target="_blank"><code>${d.n8n_url}</code></a></td></tr>
      <tr><td>Actions</td><td>
        <a href="${d.n8n_url}" target="_blank"><button class="sm">باز کردن n8n</button></a>
        <button class="secondary sm" onclick="n8nAct('restart')">Restart n8n</button>
        <button class="secondary sm" onclick="n8nAct('logs')">Logs n8n</button>
      </td></tr>
    </table>
    <pre id="aiActLog" style="display:none"></pre>`;
}
async function rotateMcpToken() {
  if (!confirm("کلید قبلی MCP از کار می‌افتد. کلید جدید ساخته شود؟")) return;
  const rr = await fetch("/api/ai-settings/rotate-mcp-token", { method:"POST" });
  const rd = await rr.json().catch(() => ({}));
  if (rd.mcp_api_token) { AI_TOKEN = rd.mcp_api_token; }
  SHOW_TOKEN = true; loadAiSettings();
}
async function n8nAct(action) {
  const r = await fetch("/api/ai-settings/n8n-action", { method:"POST", headers:{"Content-Type":"application/json"}, body: JSON.stringify({action}) });
  const d = await r.json();
  const el = document.getElementById("aiActLog");
  if (el) { el.style.display = "block"; el.textContent = d.output || JSON.stringify(d); }
  loadAiSettings();
}

async function loadWfTemplates() {
  const r = await fetch("/api/workflow-templates");
  WF_TPLS = await r.json();
  const keys = Object.keys(WF_TPLS);
  document.getElementById("wfTplSel").innerHTML = keys.map(k => `<option value="${k}">${k}</option>`).join("");
  document.getElementById("wfTplChips").innerHTML = keys.map(k => `<button class="chip" onclick="document.getElementById('wfTplSel').value='${k}';renderWfTpl()">${k.replace('.yml','')}</button>`).join("");
  renderWfTpl();
}
function setWfFolder(f) { document.getElementById("wfFolder").value = f; renderWfTpl(); }
function getRenderedWf() {
  const k = document.getElementById("wfTplSel").value;
  let txt = WF_TPLS[k] || "";
  const folder = (document.getElementById("wfFolder").value.trim() || "apps/api").replace(/^\\/+|\\/+$/g, "");
  const branch = document.getElementById("wfBranch").value || "main";
  const runner = document.getElementById("wfRunnerSel").value || "self-hosted";
  txt = txt.replace(/branches: \\[main\\]/g, `branches: [${branch}]`)
           .replace(/runs-on: .*/g, `runs-on: ${runner}`)
           .replace(/refs\\/heads\\/main/g, `refs/heads/${branch}`)
           .replace(/apps\\/api|apps\\/admin|apps\\/android\\/mobile|apps\\/mobile|services\\/app/g, folder);
  return { name: k, content: txt };
}
function renderWfTpl() { document.getElementById("wfPreview").textContent = getRenderedWf().content; }
function copyWfTpl() { navigator.clipboard?.writeText(getRenderedWf().content); }
async function genK8sManifest() {
  const workdir = document.getElementById("k8sProj").value;
  const service = document.getElementById("k8sSvcName").value.trim() || "app";
  const subdir = document.getElementById("k8sSubdir").value.trim() || ".";
  const image = document.getElementById("k8sImage").value.trim();
  const port = document.getElementById("k8sPort").value.trim() || "3000";
  const domain = document.getElementById("k8sDomain").value.trim();
  const r = await fetch("/api/k8s/generate-manifest", {
    method:"POST", headers:{"Content-Type":"application/json"},
    body: JSON.stringify({workdir, service, subdir, image, port, domain})
  });
  const d = await r.json();
  const el = document.getElementById("k8sOut");
  el.style.display = "block";
  el.textContent = d.yaml || JSON.stringify(d, null, 2);
}
async function installWfToProj() {
  const workdir = document.getElementById("wfTargetProj").value;
  const { name, content } = getRenderedWf();
  const msg = document.getElementById("wfInstallMsg");
  msg.style.display = "block";
  if (!workdir || !name) { msg.textContent = "Select a project folder and workflow template."; return; }
  const folder = document.getElementById("wfFolder").value.trim() || ".";
  const branch = document.getElementById("wfBranch").value || "main";
  const runner = document.getElementById("wfRunnerSel").value || "self-hosted";
  const r = await fetch("/api/workflow-templates/install", {
    method:"POST", headers:{"Content-Type":"application/json"},
    body: JSON.stringify({workdir, file: name, content, folder, branch, runner})
  });
  const d = await r.json();
  msg.textContent = JSON.stringify(d, null, 2);
  loadProjectWorkflows();
  loadMcWorkflows();
  loadRepoWorkflows();
}
function dlWfTpl() {
  const { name, content } = getRenderedWf();
  const a = document.createElement("a");
  a.href = URL.createObjectURL(new Blob([content], { type:"text/yaml" }));
  a.download = name || "workflow.yml";
  a.click();
}

async function loadMcWorkflows() {
  const r = await fetch("/api/mc-workflows");
  const d = await r.json();
  const tbl = document.getElementById("mcWfStorageTable");
  if (!tbl) return;
  const items = d.workflows || [];
  if (!items.length) {
    tbl.innerHTML = "<tr><td>هیچ Workflowای در Easy Cloud ذخیره نشده است.</td></tr>";
    return;
  }
  tbl.innerHTML = "<tr><th>Name</th><th>File</th><th>Size</th><th>Storage</th><th>Actions</th></tr>" +
    items.map(w => `<tr>
      <td><strong>${w.name}</strong></td>
      <td dir="ltr"><code>${w.file}</code></td>
      <td>${w.size} B</td>
      <td><span class="badge ok">minicloud</span></td>
      <td><button class="danger sm" onclick="deleteMcWorkflow('${w.file}')">Delete</button></td>
    </tr>`).join("");
}

async function deleteMcWorkflow(file) {
  await fetch("/api/mc-workflows?file=" + encodeURIComponent(file), { method: "DELETE" });
  loadMcWorkflows();
  loadRepoWorkflows();
}

async function loadRepoWorkflows() {
  const sel = document.getElementById("wfCfgRepoSel");
  if (!sel) return;
  const cur = sel.value || "";
  const r = await fetch("/api/repo-workflows?repo=" + encodeURIComponent(cur));
  const d = await r.json();
  if (d.repos && d.repos.length) {
    sel.innerHTML = d.repos.map(rp => `<option value="${rp}" ${rp === d.repo ? "selected" : ""}>${rp}</option>`).join("");
  }
  const ctbl = document.getElementById("repoWfCfgTable");
  const cfgs = d.configs || {};
  const keys = Object.keys(cfgs);
  if (!keys.length) {
    ctbl.innerHTML = "<tr><td>هیچ Workflowای به این مخزن متصل نشده است.</td></tr>";
  } else {
    ctbl.innerHTML = "<tr><th>Workflow</th><th>Branch</th><th>Folder</th><th>Path Filter</th><th>Enabled</th><th>Actions</th></tr>" +
      keys.map(f => {
        const c = cfgs[f] || {};
        const safeId = f.replace(/[^a-zA-Z0-9_-]/g, "_");
        return `<tr>
          <td dir="ltr"><code>${f}</code></td>
          <td><input id="rcb-${safeId}" dir="ltr" style="width:90px" value="${c.branch || 'main'}" /></td>
          <td><input id="rcf-${safeId}" dir="ltr" style="width:120px" value="${c.folder || '.'}" /></td>
          <td><input id="rcp-${safeId}" dir="ltr" style="width:110px" value="${c.path || '**'}" /></td>
          <td><input type="checkbox" id="rce-${safeId}" ${c.enabled ? 'checked' : ''} /></td>
          <td>
            <button class="secondary sm" onclick="saveRepoWfCfg('${d.repo}','${f}','${safeId}')">Save</button>
            <button class="danger sm" onclick="deleteRepoWfCfg('${d.repo}','${f}')">Detach</button>
          </td>
        </tr>`;
      }).join("");
  }
  const stbl = document.getElementById("repoSecretsTable");
  const secs = d.secrets || [];
  if (!secs.length) {
    stbl.innerHTML = "<tr><td>هیچ Secretای برای این مخزن ثبت نشده است.</td></tr>";
  } else {
    stbl.innerHTML = "<tr><th>Key</th><th>Value</th><th>Updated</th><th>Actions</th></tr>" +
      secs.map(s => `<tr>
        <td dir="ltr"><code>${s.key}</code></td>
        <td dir="ltr">••••••••</td>
        <td>${s.updated_at || '-'}</td>
        <td><button class="danger sm" onclick="deleteRepoSecret('${d.repo}','${s.key}')">Delete</button></td>
      </tr>`).join("");
  }
}

async function saveRepoWfCfg(repo, file, safeId) {
  const branch = document.getElementById("rcb-" + safeId).value.trim() || "main";
  const folder = document.getElementById("rcf-" + safeId).value.trim() || ".";
  const path = document.getElementById("rcp-" + safeId).value.trim() || "**";
  const enabled = document.getElementById("rce-" + safeId).checked;
  await fetch("/api/repo-workflows/config", {
    method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify({repo, file, branch, folder, path, enabled})
  });
  loadRepoWorkflows();
}

async function deleteRepoWfCfg(repo, file) {
  await fetch("/api/repo-workflows/config?repo=" + encodeURIComponent(repo) + "&file=" + encodeURIComponent(file), { method: "DELETE" });
  loadRepoWorkflows();
}

async function saveRepoSecret() {
  const repo = document.getElementById("wfCfgRepoSel").value;
  const key = document.getElementById("repoSecKey").value.trim();
  const value = document.getElementById("repoSecVal").value;
  if (!repo || !key || !value) return;
  await fetch("/api/repo-workflows/secret", {
    method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify({repo, key, value})
  });
  document.getElementById("repoSecKey").value = "";
  document.getElementById("repoSecVal").value = "";
  loadRepoWorkflows();
}

async function deleteRepoSecret(repo, key) {
  await fetch("/api/repo-workflows/secret?repo=" + encodeURIComponent(repo) + "&key=" + encodeURIComponent(key), { method: "DELETE" });
  loadRepoWorkflows();
}

async function loadRunners() {
  const r = await fetch("/api/runners");
  const d = await r.json();
  document.getElementById("runnerStatusTable").innerHTML = `
    <tr><td>Directory</td><td dir="ltr">${d.dir}</td></tr>
    <tr><td>Binary Staged</td><td>${badge(d.staged)}</td></tr>
    <tr><td>Registered (.runner)</td><td>${badge(d.registered)}</td></tr>
    <tr><td>Systemd Service</td><td>${badge(d.service_state)} <code dir="ltr">${d.service_name || "-"}</code></td></tr>
    <tr><td>Proxy Configured</td><td dir="ltr">${d.proxy || "none"}</td></tr>`;
}
async function saveRunnerProxy() {
  const proxy = document.getElementById("runProxy").value.trim();
  showRunnerLog("Saving proxy...");
  const r = await fetch("/api/runners/proxy", {
    method:"POST", headers:{"Content-Type":"application/json"},
    body: JSON.stringify({proxy})
  });
  showRunnerLog(JSON.stringify(await r.json(), null, 2));
  loadRunners();
}
async function fetchRunnerToken() {
  const url = document.getElementById("runRepoUrl").value.trim();
  showRunnerLog("Requesting registration token from GitHub API...");
  const r = await fetch("/api/runners/token", {
    method:"POST", headers:{"Content-Type":"application/json"},
    body: JSON.stringify({url})
  });
  const d = await r.json();
  if (d.token) {
    document.getElementById("runToken").value = d.token;
    showRunnerLog("Registration token received and filled in!");
  } else {
    showRunnerLog(JSON.stringify(d, null, 2));
  }
}
function showRunnerLog(txt) { const el = document.getElementById("runnerLog"); el.style.display = "block"; el.textContent = txt; }
async function registerRunner() {
  const url = document.getElementById("runRepoUrl").value.trim();
  const token = document.getElementById("runToken").value.trim();
  const name = document.getElementById("runName").value.trim() || "EasyCloud";
  const labels = document.getElementById("runLabels").value.trim() || "self-hosted,linux,x64,EasyCloud";
  const proxy = document.getElementById("runProxy").value.trim();
  if (!url || !token) { showRunnerLog("Repo URL and Registration Token are required."); return; }
  showRunnerLog("Registering runner...");
  const r = await fetch("/api/runners/register", { method:"POST", headers:{"Content-Type":"application/json"}, body: JSON.stringify({url, token, name, labels, proxy}) });
  const d = await r.json(); showRunnerLog(d.output || JSON.stringify(d, null, 2)); loadRunners(); loadStatus();
}
async function runnerAct(action) {
  showRunnerLog(`Running ${action}...`);
  const r = await fetch("/api/runners/action", { method:"POST", headers:{"Content-Type":"application/json"}, body: JSON.stringify({action}) });
  const d = await r.json(); showRunnerLog(d.output || JSON.stringify(d, null, 2)); loadRunners(); loadStatus();
}

function buildGhManifest() {
  const name = (document.getElementById("ghAppName") || {}).value || "easycloud-app";
  const manifest = {
    name,
    url: "https://cloud.example.com/",
    hook_attributes: {
      url: "https://cloud.example.com/n8n/webhook/github",
      active: false
    },
    callback_urls: ["https://cloud.example.com/api/github/callback"],
    redirect_url: "https://cloud.example.com/api/github/app-created",
    public: false,
    default_permissions: {
      metadata: "read",
      contents: "write",
      actions: "write",
      administration: "write",
      pull_requests: "read",
      emails: "read"
    },
    default_events: ["push", "pull_request", "workflow_run"]
  };
  const jsonStr = JSON.stringify(manifest, null, 2);
  const inp = document.getElementById("ghManifestInput");
  const pre = document.getElementById("ghManifestPreview");
  if (inp) inp.value = jsonStr;
  if (pre) pre.textContent = jsonStr;
}
async function loadGhStatus() {
  const el = document.getElementById("ghConnBanner");
  if (!el) return;
  try {
    const r = await fetch("/api/github/status");
    const d = await r.json();
    if (d.connected) {
      el.innerHTML = `${badge("active")} GitHub connected${d.user ? ' as <strong>@' + d.user + '</strong>' : ''} · ${d.repo_count} cached repos · <button class="secondary sm" onclick="syncGhRepos()">↻ Sync Repos</button>`;
    } else if (d.has_token) {
      el.innerHTML = `${badge("warning")} GitHub token saved (${d.error || "unreachable"}) · ${d.repo_count} cached repos · <button class="secondary sm" onclick="openPanel('ai-github')">Connect / Update Token</button>`;
    } else {
      el.innerHTML = `${badge("inactive")} GitHub not connected · ${d.repo_count} cached repos · <button class="sm" onclick="openPanel('ai-github')">اتصال به GitHub</button>`;
    }
  } catch (e) {
    el.textContent = "GitHub status error: " + e;
  }
}
async function saveGhToken() {
  const tok = document.getElementById("ghPatInput").value.trim();
  const log = document.getElementById("ghConnLog");
  log.style.display = "block";
  if (!tok) { log.textContent = "Please enter a GitHub token."; return; }
  log.textContent = "Saving token and verifying...";
  const r = await fetch("/api/github/token", { method:"POST", headers:{"Content-Type":"application/json"}, body: JSON.stringify({token: tok}) });
  const d = await r.json();
  log.textContent = JSON.stringify(d, null, 2);
  document.getElementById("ghPatInput").value = "";
  loadGhStatus(); loadProjects();
}
async function syncGhRepos() {
  const log = document.getElementById("ghConnLog");
  if (log) { log.style.display = "block"; log.textContent = "Syncing repositories from GitHub..."; }
  const r = await fetch("/api/github/repos/sync", { method:"POST" });
  const d = await r.json();
  if (log) log.textContent = JSON.stringify(d, null, 2);
  loadGhStatus(); loadProjects();
}
async function loadUsers() {
  const r = await fetch("/api/users");
  const d = await r.json();
  const roleBadge = role => role === "admin" ? badge("active").replace("active","admin") : (role === "operator" ? badge("warning").replace("warning","operator") : `<span class="badge badge-err">viewer</span>`);
  const statusBadge = u => {
    const st = u.status || (u.active ? "active" : "pending");
    if (st === "active" && u.active) return badge("active");
    if (st === "pending") return `<span class="badge warn">pending</span>`;
    return `<span class="badge err">${st}</span>`;
  };
  document.getElementById("usersTable").innerHTML = "<tr><th>User</th><th>Email</th><th>Mobile</th><th>Role</th><th>Status</th><th>Created</th><th>Actions</th></tr>" +
    (d.users || []).map(u => `<tr>
      <td dir="ltr"><strong>${u.username}</strong></td>
      <td dir="ltr">${u.email || "-"}</td>
      <td dir="ltr">${u.mobile || "-"}</td>
      <td>${roleBadge(u.role)}</td>
      <td>${statusBadge(u)}</td>
      <td dir="ltr">${u.created_at}</td>
      <td>
        ${u.username !== "admin" && (!u.active || u.status === "pending") ? `<button class="sm" onclick="approveUser('${u.username}','approve')">Approve</button>` : ""}
        ${u.username !== "admin" && (u.status === "pending" || u.active) ? `<button class="secondary sm" onclick="approveUser('${u.username}','reject')">Reject</button>` : ""}
        <select onchange="updateUserRole('${u.username}', this.value)">
          <option value="admin" ${u.role==="admin"?"selected":""}>admin</option>
          <option value="operator" ${u.role==="operator"?"selected":""}>operator</option>
          <option value="viewer" ${u.role==="viewer"?"selected":""}>viewer</option>
        </select>
        <button class="secondary sm" onclick="resetUserPass('${u.username}')">Reset Password</button>
        ${u.username === "admin" ? "" : `<button class="danger sm" onclick="deleteUser('${u.username}')">حذف</button>`}
      </td>
    </tr>`).join("");
}
function showUsersLog(txt) { const el = document.getElementById("usersLog"); el.style.display="block"; el.textContent = txt; }
async function addUser() {
  const username = document.getElementById("uName").value.trim();
  const password = document.getElementById("uPass").value;
  const role = document.getElementById("uRole").value;
  if (!username || !password) { showUsersLog("Username and password are required."); return; }
  const r = await fetch("/api/users", { method:"POST", headers:{"Content-Type":"application/json"}, body: JSON.stringify({username, password, role}) });
  const d = await r.json(); showUsersLog(JSON.stringify(d, null, 2));
  document.getElementById("uName").value = ""; document.getElementById("uPass").value = "";
  loadUsers();
}
async function updateUserRole(username, role) {
  const r = await fetch("/api/users/role", { method:"POST", headers:{"Content-Type":"application/json"}, body: JSON.stringify({username, role}) });
  showUsersLog(JSON.stringify(await r.json(), null, 2)); loadUsers();
}
async function resetUserPass(username) {
  const password = prompt("New password for " + username + ":");
  if (!password) return;
  const r = await fetch("/api/users/password", { method:"POST", headers:{"Content-Type":"application/json"}, body: JSON.stringify({username, password}) });
  showUsersLog(JSON.stringify(await r.json(), null, 2));
}
async function approveUser(username, action) {
  const r = await fetch("/api/users/approve", { method:"POST", headers:{"Content-Type":"application/json"}, body: JSON.stringify({username, action}) });
  showUsersLog(JSON.stringify(await r.json(), null, 2));
  loadUsers();
}
async function deleteUser(username) {
  if (!confirm("Delete user " + username + "?")) return;
  await fetch("/api/users?username=" + encodeURIComponent(username), { method:"DELETE" });
  loadUsers();
}
async function loadPassive() {
  const r = await fetch("/api/passive-runner");
  const d = await r.json();
  const sel = document.getElementById("prWorkdir");
  const cur = sel.value;
  sel.innerHTML = (d.projects || []).map(p => `<option value="${p}">${p}</option>`).join("");
  if (cur && (d.projects || []).includes(cur)) sel.value = cur;
  const tSel = document.getElementById("wfTargetProj");
  if (tSel) {
    const tCur = tSel.value;
    tSel.innerHTML = (d.projects || []).map(p => `<option value="${p}">${p}</option>`).join("");
    if (tCur && (d.projects || []).includes(tCur)) tSel.value = tCur;
  }
  const kSel = document.getElementById("k8sProj");
  if (kSel) {
    const kCur = kSel.value;
    kSel.innerHTML = (d.projects || []).map(p => `<option value="${p}">${p}</option>`).join("");
    if (kCur && (d.projects || []).includes(kCur)) kSel.value = kCur;
  }
  loadProjectWorkflows();
  document.getElementById("prJobsTable").innerHTML =
    "<tr><th>ID</th><th>Action</th><th>Workdir</th><th>Status</th><th>Started</th><th>Log</th></tr>" +
    (d.jobs || []).slice().reverse().map(j => `<tr>
      <td dir="ltr"><code>${j.id}</code></td>
      <td dir="ltr">${j.action}</td>
      <td dir="ltr">${j.workdir}</td>
      <td>${badge(j.status)}</td>
      <td dir="ltr">${(j.started_at||"").slice(11,19)}</td>
      <td><button class="secondary sm" onclick="viewPassiveLog('${j.id}')">Logs</button></td>
    </tr>`).join("");
}
async function loadProjectWorkflows() {
  const wd = document.getElementById("prWorkdir").value;
  if (!wd) return;
  const r = await fetch("/api/project-workflows?workdir=" + encodeURIComponent(wd));
  const d = await r.json();
  const tbl = document.getElementById("prWfTable");
  if (!d.workflows || !d.workflows.length) {
    tbl.innerHTML = "<tr><td>هیچ Workflowای در Easy Cloud برای این مخزن ذخیره نشده است.</td></tr>";
    return;
  }
  tbl.innerHTML = "<tr><th>Workflow</th><th>File</th><th>Branch Condition</th><th>Path Filter</th><th>Auto on Sync</th><th>Actions</th></tr>" +
    d.workflows.map(w => {
      const rule = (d.rules || {})[w.file] || {branch:"main", path:"**", enabled:false};
      return `<tr>
        <td><strong>${w.name}</strong></td>
        <td dir="ltr"><code>${w.file}</code></td>
        <td><input id="wfb-${w.file}" dir="ltr" style="width:90px" value="${rule.branch||'main'}" /></td>
        <td><input id="wfp-${w.file}" dir="ltr" style="width:120px" value="${rule.path||'**'}" /></td>
        <td><input type="checkbox" id="wfe-${w.file}" ${rule.enabled?'checked':''} /></td>
        <td>
          <button class="secondary sm" onclick="saveWfRule('${wd}','${w.file}')">Save Rule</button>
          <button class="sm" onclick="runPassivePreset('docker-deploy')">Run</button>
        </td>
      </tr>`;
    }).join("");
}
async function saveWfRule(workdir, file) {
  const branch = document.getElementById("wfb-"+file).value.trim() || "main";
  const path = document.getElementById("wfp-"+file).value.trim() || "**";
  const enabled = document.getElementById("wfe-"+file).checked;
  const r = await fetch("/api/project-workflows/rule", {
    method:"POST", headers:{"Content-Type":"application/json"},
    body: JSON.stringify({workdir, file, branch, path, enabled})
  });
  document.getElementById("prLogBox").textContent = JSON.stringify(await r.json(), null, 2);
}
async function runPassivePreset(action) {
  document.getElementById("prAction").value = action;
  runPassiveJob();
}
async function runPassiveJob() {
  const workdir = document.getElementById("prWorkdir").value;
  const action = document.getElementById("prAction").value;
  const custom_cmd = document.getElementById("prCustomCmd").value;
  const r = await fetch("/api/passive-runner/run", {
    method:"POST", headers:{"Content-Type":"application/json"},
    body: JSON.stringify({workdir, action, custom_cmd})
  });
  const d = await r.json();
  document.getElementById("prLogBox").textContent = JSON.stringify(d, null, 2);
  setTimeout(() => { loadPassive(); if (d.job && d.job.id) viewPassiveLog(d.job.id); }, 1200);
}
async function viewPassiveLog(id) {
  const r = await fetch("/api/passive-runner/log?id=" + encodeURIComponent(id));
  const d = await r.json();
  document.getElementById("prLogBox").textContent = d.log || "";
}
async function loadTenants() {
  const [tr, ur] = await Promise.all([fetch("/api/tenants"), fetch("/api/users")]);
  const td = await tr.json();
  const ud = await ur.json();
  const tenants = td.tenants || [];
  const users = ud.users || [];
  const tOpts = tenants.map(t => `<option value="${t.id}">${t.name} (#${t.id})</option>`).join("");
  const np = document.getElementById("newProjTenant"); if (np) np.innerHTML = tOpts;
  const ta = document.getElementById("taTenant"); if (ta) ta.innerHTML = tOpts;
  const pf = document.getElementById("projTenantFilter");
  if (pf) { const cur = pf.value; pf.innerHTML = `<option value="0">All Tenants</option>` + tOpts; if (cur) pf.value = cur; }
  const tu = document.getElementById("taUser"); if (tu) tu.innerHTML = users.map(u => `<option value="${u.username}">${u.username}</option>`).join("");
  const tbl = document.getElementById("tenantsTable");
  if (tbl) {
    tbl.innerHTML = "<tr><th>ID</th><th>Name</th><th>Slug</th><th>Assigned Users</th><th>Actions</th></tr>" +
      tenants.map(t => `<tr>
        <td>#${t.id}</td>
        <td><strong>${t.name}</strong></td>
        <td dir="ltr"><code>${t.slug}</code></td>
        <td dir="ltr">${(t.users||[]).join(", ") || "-"}</td>
        <td>${t.id===1?"":`<button class="danger sm" onclick="delTenant(${t.id})">حذف</button>`}</td>
      </tr>`).join("");
  }
}
async function addTenant() {
  const name = document.getElementById("tName").value.trim();
  if (!name) return;
  await fetch("/api/tenants", { method:"POST", headers:{"Content-Type":"application/json"}, body: JSON.stringify({name}) });
  document.getElementById("tName").value = "";
  loadTenants();
}
async function assignTenant(action) {
  const username = document.getElementById("taUser").value;
  const tenant_id = Number(document.getElementById("taTenant").value);
  await fetch("/api/tenants/assign", { method:"POST", headers:{"Content-Type":"application/json"}, body: JSON.stringify({username, tenant_id, action}) });
  loadTenants();
}
async function delTenant(id) {
  if (!confirm("Delete tenant #" + id + "?")) return;
  await fetch("/api/tenants?id=" + id, { method:"DELETE" });
  loadTenants();
}
function filterGcpNav(q) {
  const s = (q || "").trim().toLowerCase();
  document.querySelectorAll(".sidebar .nav-item").forEach(btn => {
    const txt = (btn.textContent || "").toLowerCase();
    btn.style.display = (!s || txt.includes(s)) ? "" : "none";
  });
}
let WIZ_SRC = "git";
function openAppWizard() { openPanel("projects"); document.getElementById("appWizardBody").style.display = "block"; setWizStep(1); }
function toggleWizardBody() { const el = document.getElementById("appWizardBody"); el.style.display = el.style.display === "none" ? "block" : "none"; }
function setWizStep(n) {
  for (let i = 1; i <= 6; i++) {
    const el = document.getElementById("wizStep" + i);
    if (el) el.style.display = (i === n) ? "block" : "none";
  }
  document.querySelectorAll("#wizStepTabs .chip").forEach((c, idx) => c.classList.toggle("active", idx + 1 === n));
}
function setWizSource(t) {
  WIZ_SRC = t;
  document.getElementById("wizSrcGit").style.display = t === "git" ? "block" : "none";
  document.getElementById("wizSrcDocker").style.display = t === "docker_image" ? "block" : "none";
  document.getElementById("wizSrcPkg").style.display = t === "helm" ? "block" : "none";
  document.getElementById("srcTabGit").classList.toggle("active", t === "git");
  document.getElementById("srcTabDocker").classList.toggle("active", t === "docker_image");
  document.getElementById("srcTabPkg").classList.toggle("active", t === "helm");
}
function toggleWizTargetFields() {
  const k = document.getElementById("wizTarget").value === "k8s";
  document.getElementById("wizNamespace").style.display = k ? "inline-block" : "none";
  document.getElementById("wizDeployPath").style.display = k ? "none" : "inline-block";
}
async function loadWizData() {
  const [pr, wr, tr, ar] = await Promise.all([fetch("/api/projects"), fetch("/api/mc-workflows"), fetch("/api/tenants"), fetch("/api/apps")]);
  const pd = await pr.json(), wd = await wr.json(), td = await tr.json(), ad = await ar.json();
  const rSel = document.getElementById("wizRepoSel");
  if (rSel && pd.repos) rSel.innerHTML = pd.repos.map(x => `<option value="${x.repo}">${x.repo}</option>`).join("");
  const tSel = document.getElementById("wizTenant");
  if (tSel && td.tenants) tSel.innerHTML = td.tenants.map(t => `<option value="${t.id}">${t.name}</option>`).join("");
  const wfBox = document.getElementById("wizWfList");
  if (wfBox) {
    const names = new Set((wd.workflows || []).map(w => w.file));
    Object.keys(WF_TPLS || {}).forEach(k => names.add(k));
    wfBox.innerHTML = Array.from(names).map(f => `<label class="chip"><input type="checkbox" class="wiz-wf-chk" value="${f}" /> ${f}</label>`).join("");
  }
  const tbl = document.getElementById("wizAppsTable");
  if (tbl) {
    const apps = ad.apps || [];
    tbl.innerHTML = apps.length ? "<tr><th>App</th><th>Source</th><th>Domain</th><th>Target</th><th>Status</th><th>Actions</th></tr>" +
      apps.map(a => `<tr>
        <td dir="ltr"><strong>${a.name}</strong></td>
        <td dir="ltr">${a.source_type}</td>
        <td dir="ltr">${a.domain || "-"}</td>
        <td dir="ltr">${a.target_type}</td>
        <td>${badge(a.status)}</td>
        <td>
          <button class="secondary sm" onclick="deployWizApp('${a.id}',true)">Manifest</button>
          <button class="sm" onclick="deployWizApp('${a.id}',false)">Run</button>
          <button class="danger sm" onclick="deleteWizApp('${a.id}')">Delete</button>
        </td>
      </tr>`).join("") : "<tr><td>No wizard apps created yet.</td></tr>";
  }
}
async function loadWizRepos() { await syncGhRepos(); await loadWizData(); }
async function submitAppWizard(dryRun) {
  const srcType = WIZ_SRC === "helm" ? document.getElementById("wizPkgKind").value : WIZ_SRC;
  const source_config = srcType === "git"
    ? { org: document.getElementById("wizOrg").value.trim(), repo: document.getElementById("wizRepoSel").value, ref: document.getElementById("wizBranch").value.trim() || "main", subfolder: document.getElementById("wizSubfolder").value.trim() || "." }
    : (srcType === "docker_image"
      ? { image: document.getElementById("wizImage").value.trim(), tag: document.getElementById("wizTag").value.trim() || "latest" }
      : { chart: document.getElementById("wizPkgRef").value.trim(), content: document.getElementById("wizPkgRef").value.trim() });
  const env = {};
  (document.getElementById("wizEnvText").value || "").split(",").forEach(p => {
    const i = p.indexOf("=");
    if (i > 0) env[p.slice(0, i).trim()] = p.slice(i + 1).trim();
  });
  const secrets = {};
  (document.getElementById("wizSecretText").value || "").split(",").forEach(p => {
    const i = p.indexOf("=");
    if (i > 0) secrets[p.slice(0, i).trim()] = p.slice(i + 1).trim();
  });
  const workflows = Array.from(document.querySelectorAll(".wiz-wf-chk:checked")).map(c => ({
    file: c.value, branch: document.getElementById("wizBranch").value.trim() || "main",
    folder: document.getElementById("wizSubfolder").value.trim() || "."
  }));
  const payload = {
    name: document.getElementById("wizAppName").value.trim(),
    tenant_id: Number(document.getElementById("wizTenant").value || 1),
    source_type: srcType,
    source_config,
    domain: document.getElementById("wizDomain").value.trim(),
    runtime_config: { port: Number(document.getElementById("wizPort").value || 3000), replicas: Number(document.getElementById("wizReplicas").value || 1), env },
    target_type: document.getElementById("wizTarget").value,
    target_config: { namespace: document.getElementById("wizNamespace").value.trim() || "default", deploy_path: document.getElementById("wizDeployPath").value.trim(), storage_size: document.getElementById("wizStorageSize").value.trim() },
    workflows, secrets, dry_run: dryRun, deploy_now: true
  };
  const r = await fetch("/api/apps", { method:"POST", headers:{"Content-Type":"application/json"}, body: JSON.stringify(payload) });
  const out = document.getElementById("wizOut");
  out.style.display = "block";
  out.textContent = JSON.stringify(await r.json(), null, 2);
  loadWizData();
}
async function deployWizApp(id, dryRun) {
  const r = await fetch(`/api/apps/${encodeURIComponent(id)}/deploy`, { method:"POST", headers:{"Content-Type":"application/json"}, body: JSON.stringify({dry_run: dryRun}) });
  const out = document.getElementById("wizOut");
  out.style.display = "block";
  out.textContent = JSON.stringify(await r.json(), null, 2);
  loadWizData();
}
async function deleteWizApp(id) { await fetch(`/api/apps/${encodeURIComponent(id)}`, { method:"DELETE" }); loadWizData(); }
async function loadMailSettings() {
  const r = await fetch("/api/mail/settings");
  if (!r.ok) return;
  const d = await r.json();
  if (document.getElementById("mailHost")) {
    document.getElementById("mailHost").value = d.host || "";
    document.getElementById("mailPort").value = d.port || "587";
    document.getElementById("mailTls").value = d.tls_mode || "starttls";
    document.getElementById("mailUser").value = d.user || "";
    document.getElementById("mailFrom").value = d.from_addr || "";
    document.getElementById("mailAdmin").value = d.admin_email || "";
  }
}
async function saveMailSettings() {
  const body = {
    host: document.getElementById("mailHost").value.trim(),
    port: document.getElementById("mailPort").value.trim() || "587",
    tls_mode: document.getElementById("mailTls").value,
    user: document.getElementById("mailUser").value.trim(),
    pass: document.getElementById("mailPass").value,
    from_addr: document.getElementById("mailFrom").value.trim(),
    admin_email: document.getElementById("mailAdmin").value.trim(),
  };
  const r = await fetch("/api/mail/settings", { method:"POST", headers:{"Content-Type":"application/json"}, body: JSON.stringify(body) });
  const el = document.getElementById("mailMsg"); el.style.display = "block";
  el.textContent = JSON.stringify(await r.json(), null, 2);
  document.getElementById("mailPass").value = "";
}
async function sendTestMail() {
  const to = document.getElementById("mailTestTo").value.trim() || document.getElementById("mailAdmin").value.trim();
  const r = await fetch("/api/mail/test", { method:"POST", headers:{"Content-Type":"application/json"}, body: JSON.stringify({to}) });
  const el = document.getElementById("mailMsg"); el.style.display = "block";
  el.textContent = JSON.stringify(await r.json(), null, 2);
}
let DASH_MODE = localStorage.getItem("dash_mode") || "workspace";
function applyDashMode() {
  const isAdv = DASH_MODE === "advanced";
  const btn = document.getElementById("modeSwitchBtn");
  if (btn) btn.textContent = isAdv ? "🛠 Advanced Mode" : "🧭 App Workspace";
  document.body.classList.toggle("sb-collapsed", !isAdv);
  if (!isAdv) openPanel("workspace");
}
function toggleDashMode() {
  DASH_MODE = DASH_MODE === "workspace" ? "advanced" : "workspace";
  localStorage.setItem("dash_mode", DASH_MODE);
  applyDashMode();
}
function switchWsTab(tab) {
  document.getElementById("wsTabCluster").style.display = tab === "cluster" ? "block" : "none";
  document.getElementById("wsTabActions").style.display = tab === "actions" ? "block" : "none";
  document.getElementById("wsTabClusterBtn").classList.toggle("active", tab === "cluster");
  document.getElementById("wsTabActionsBtn").classList.toggle("active", tab === "actions");
}
function genWsRandomDomain() {
  const app = (document.getElementById("wsAppSel")?.value || "app").replace(/[^a-z0-9-]+/gi, "-").toLowerCase();
  const env = document.getElementById("wsSvcEnv")?.value || "test";
  const rnd = Math.random().toString(36).slice(2, 6);
  const el = document.getElementById("wsSvcDomain");
  if (el) el.value = `${app}-${env}-${rnd}.example.com`;
}
let WS_APPS_META = {};
async function loadWsAll() {
  const [ar, pr, gr, kr] = await Promise.all([fetch("/api/apps"), fetch("/api/projects"), fetch("/api/github/status"), fetch("/api/k8s/services")]);
  const ad = await ar.json(), pd = await pr.json(), gd = await gr.json(), kd = await kr.json();
  WS_GH_CONNECTED = !!gd.connected;
  const liveApps = new Set((kd.services || []).filter(s => s.ready && s.phase === "Running").map(s => s.app));
  WS_APPS_META = {};
  (ad.apps || []).forEach(a => { WS_APPS_META[a.name] = { name: a.name, repo: (a.source_config||{}).repo || "", source_type: a.source_type, namespace: (a.target_config||{}).namespace || "dev", workdir: (a.target_config||{}).deploy_path || ("/opt/projects/" + a.name), live: liveApps.has(a.name) }; });
  (pd.projects || []).forEach(p => {
    const svc = (p.services || [])[0] || {};
    const key = p.slug || p.name.toLowerCase().replace(/[^a-z0-9-]+/g, "-");
    if (!WS_APPS_META[key]) WS_APPS_META[key] = { name: key, repo: svc.repo || "", source_type: "git", workdir: svc.deployPath || ("/opt/projects/" + key), live: liveApps.has(key) };
  });
  const repoSel = document.getElementById("wsNewProjRepo");
  if (repoSel && pd.repos) {
    repoSel.innerHTML = pd.repos.map(r => `<option value="${r.repo}">${r.repo}</option>`).join("");
  }
  renderWsHome();
}
function onWsAppChange() { genWsRandomDomain(); loadWsAll(); }
async function loadWsK8sServices() {
  const app = document.getElementById("wsAppSel")?.value || "";
  const r = await fetch("/api/k8s/services?app=" + encodeURIComponent(app));
  const d = await r.json();
  const tbl = document.getElementById("wsK8sTable");
  if (!tbl) return;
  const rows = d.services || [];
  if (!rows.length) {
    tbl.innerHTML = `<tr><td>هیچ سرویس در حال اجرایی برای <code>${app || "app"}</code> در کلاستر یافت نشد — از فرم بالا در محیط Test یا Prod دپلوی کنید.</td></tr>`;
    return;
  }
  tbl.innerHTML = "<tr><th>Env / NS</th><th>Pod</th><th>Status</th><th>CPU / RAM</th><th>PVC</th><th>Domain</th><th>Controls</th></tr>" +
    rows.map(s => `<tr>
      <td><span class="badge ${s.namespace==='prod'?'ok':'warn'}">${s.namespace}</span></td>
      <td dir="ltr"><code>${s.pod}</code></td>
      <td>${badge(s.ready && s.phase === "Running" ? "running" : s.phase.toLowerCase())} (↻${s.restarts})</td>
      <td dir="ltr">${s.cpu} / ${s.memory}</td>
      <td dir="ltr">${s.pvc}</td>
      <td dir="ltr">${s.domain ? `<a href="https://${s.domain}" target="_blank">${s.domain} ↗</a>` : "-"}</td>
      <td>
        <button class="secondary sm" onclick="ctrlWsK8s('${s.app}','${s.namespace}','logs')">Logs</button>
        <button class="secondary sm" onclick="ctrlWsK8s('${s.app}','${s.namespace}','restart')">Restart</button>
        <button class="secondary sm" onclick="scaleWsK8s('${s.app}','${s.namespace}')">Scale</button>
        <button class="danger sm" onclick="ctrlWsK8s('${s.app}','${s.namespace}','delete')">Delete</button>
      </td>
    </tr>`).join("");
}
async function deployWsToK8s() {
  const app = document.getElementById("wsAppSel").value || "app";
  const env = document.getElementById("wsSvcEnv").value || "test";
  const image = document.getElementById("wsSvcImage").value.trim() || "nginx:alpine";
  const port = Number(document.getElementById("wsSvcPort").value || 80);
  const domain = document.getElementById("wsSvcDomain").value.trim();
  const r = await fetch("/api/k8s/service/deploy", {
    method: "POST", headers: {"Content-Type":"application/json"},
    body: JSON.stringify({name: app, namespace: env, image, port, domain, replicas: 1})
  });
  const el = document.getElementById("wsClusterLog");
  el.style.display = "block";
  const d = await r.json();
  el.textContent = JSON.stringify(d, null, 2);
  toast(d.ok ? `✓ ${app} روی ${env} مستقر شد` : "خطا در استقرار", d.ok ? "ok" : "err", `Deploy ${app} (${env})`, d);
  loadWsK8sServices();
}
function quickWsDeploy(env) {
  document.getElementById("wsSvcEnv").value = env;
  genWsRandomDomain();
  switchWsTab("cluster");
  deployWsToK8s();
}
async function ctrlWsK8s(name, namespace, action) {
  const r = await fetch("/api/k8s/service/control", {
    method: "POST", headers: {"Content-Type":"application/json"},
    body: JSON.stringify({name, namespace, action})
  });
  const el = document.getElementById("wsClusterLog");
  el.style.display = "block";
  const d = await r.json();
  const txt = d.output || JSON.stringify(d, null, 2);
  el.textContent = txt;
  if (action === "logs") openLogDrawer(`${name} (${namespace}) Logs`, txt);
  else toast(`${action}: ${name}`, d.ok ? "ok" : "err", `${name} (${action})`, txt);
  if (action !== "logs") setTimeout(loadWsK8sServices, 1200);
}
async function scaleWsK8s(name, namespace) {
  const rep = prompt(`Replicas for ${name} (${namespace}):`, "2");
  if (rep === null) return;
  const r = await fetch("/api/k8s/service/control", {
    method: "POST", headers: {"Content-Type":"application/json"},
    body: JSON.stringify({name, namespace, action: "scale", replicas: Number(rep)})
  });
  const el = document.getElementById("wsClusterLog");
  el.style.display = "block";
  el.textContent = JSON.stringify(await r.json(), null, 2);
  setTimeout(loadWsK8sServices, 1200);
}
let WS_PREFLIGHT = { next_step: 1 };
let WS_PENDING_ACTION = null;

function focusWsGuideStep(n) {
  document.getElementById("wsInlineGhBox").style.display = (n === 1 && !WS_PREFLIGHT.github_connected) ? "flex" : "none";
  document.getElementById("wsInlineSyncBox").style.display = (n === 2 && !WS_PREFLIGHT.is_git && WS_PREFLIGHT.repo) ? "flex" : "none";
  document.getElementById("wsInlineWfBox").style.display = (n === 4) ? "flex" : "none";
  if (n === 3) { switchWsTab("cluster"); genWsRandomDomain(); }
  if (n === 4) { switchWsTab("actions"); }
}

async function loadWsPreflight() {
  const app = document.getElementById("wsAppSel")?.value || "";
  const meta = WS_APPS_META[app] || {};
  const wd = meta.workdir || ("/opt/projects/" + app);
  const repo = meta.repo || "";
  const r = await fetch(`/api/workspace/preflight?app=${encodeURIComponent(app)}&workdir=${encodeURIComponent(wd)}&repo=${encodeURIComponent(repo)}`);
  if (!r.ok) return;
  WS_PREFLIGHT = await r.json();
  const s1 = !!WS_PREFLIGHT.github_connected;
  const s2 = !!WS_PREFLIGHT.is_git;
  const s3 = (WS_PREFLIGHT.k8s_services_count || 0) > 0;
  const s4 = (WS_PREFLIGHT.workflows_count || 0) > 0;
  const states = [s1, s2, s3, s4];
  const labels = ["1. اتصال GitHub", "2. همگام‌سازی مخزن", "3. سرویس کلاستر (k3s)", "4. بیلد / اکشن و APK"];
  const nextStep = WS_PREFLIGHT.next_step || 1;
  states.forEach((ok, idx) => {
    const el = document.getElementById("wsStepPill" + (idx + 1));
    if (!el) return;
    el.textContent = (ok ? "✓ " : (idx + 1 === nextStep ? "● " : "")) + labels[idx];
    el.classList.toggle("active", idx + 1 === nextStep);
  });
  const msgEl = document.getElementById("wsGuideMsg");
  if (msgEl) {
    if (!s1) msgEl.textContent = "گام ۱: هنوز به GitHub متصل نیستید — توکن خود را در کادر زیر وارد کنید:";
    else if (!s2 && repo) msgEl.textContent = `گام ۲: مخزن ${repo} هنوز روی سرور Sync نشده است — دکمه Clone/Sync را بزنید:`;
    else if (!s3) msgEl.textContent = `گام ۳: هنوز سرویسی برای ${app} در کلاستر k3s اجرا نشده — از تب کلاستر دپلوی کنید:`;
    else if (!s4) msgEl.textContent = `گام ۴ (پیشنهادی): برای ${app} هنوز Workflowای در Easy Cloud متصل نشده — از زیر متصل کنید یا اکشن را اجرا کنید:`;
    else msgEl.textContent = `✓ همه مراحل برای ${app} آماده است — می‌توانید سرویس را مدیریت یا بیلد/APK اجرا کنید.`;
  }
  const wfSel = document.getElementById("wsInlineWfSel");
  if (wfSel && typeof WF_TPLS === "object") {
    wfSel.innerHTML = Object.keys(WF_TPLS).map(k => `<option value="${k}">${k}</option>`).join("");
  }
  focusWsGuideStep(nextStep);
}

async function saveWsInlineGhToken() {
  const token = document.getElementById("wsInlineGhTok").value.trim();
  if (!token) return;
  const r = await fetch("/api/github/token", { method:"POST", headers:{"Content-Type":"application/json"}, body: JSON.stringify({token}) });
  const d = await r.json();
  document.getElementById("wsGuideMsg").textContent = d.connected ? ("✓ متصل شد: " + d.user) : (d.error || "خطا در اتصال");
  if (d.connected) {
    document.getElementById("wsInlineGhTok").value = "";
    await syncGhRepos();
    await loadWsAll();
  }
}

async function runWsInlineSync(continueAction) {
  const app = document.getElementById("wsAppSel")?.value || "";
  const meta = WS_APPS_META[app] || {};
  const msgEl = document.getElementById("wsGuideMsg");
  msgEl.textContent = "در حال Clone / Sync مخزن روی سرور...";
  const r = await fetch("/api/workspace/sync-repo", {
    method:"POST", headers:{"Content-Type":"application/json"},
    body: JSON.stringify({repo: meta.repo || "", workdir: meta.workdir || ("/opt/projects/" + app)})
  });
  const d = await r.json();
  msgEl.textContent = d.ok ? "✓ مخزن با موفقیت همگام‌سازی شد." : ("خطا: " + (d.error || d.output));
  await loadWsPreflight();
  if (d.ok && continueAction && WS_PENDING_ACTION) {
    const act = WS_PENDING_ACTION; WS_PENDING_ACTION = null;
    await runWsAction(act, true);
  }
}

async function attachWsInlineWf() {
  const app = document.getElementById("wsAppSel")?.value || "";
  const meta = WS_APPS_META[app] || {};
  const file = document.getElementById("wsInlineWfSel").value;
  const content = (WF_TPLS && WF_TPLS[file]) || "";
  if (!file || !content) return;
  await fetch("/api/workflow-templates/install", {
    method:"POST", headers:{"Content-Type":"application/json"},
    body: JSON.stringify({workdir: meta.workdir || ("/opt/projects/" + app), repo: meta.repo || app, file, content, branch: "main", folder: "."})
  });
  await loadWsPreflight();
  loadMcWorkflows(); loadRepoWorkflows();
}

async function saveWsInlineSec() {
  const app = document.getElementById("wsAppSel")?.value || "";
  const meta = WS_APPS_META[app] || {};
  const key = document.getElementById("wsInlineSecKey").value.trim();
  const value = document.getElementById("wsInlineSecVal").value;
  if (!key || !value) return;
  await fetch("/api/repo-workflows/secret", {
    method:"POST", headers:{"Content-Type":"application/json"},
    body: JSON.stringify({repo: meta.repo || app, key, value})
  });
  document.getElementById("wsInlineSecKey").value = "";
  document.getElementById("wsInlineSecVal").value = "";
  await loadWsPreflight();
}

async function runWsAction(action, skipPreflight) {
  const app = document.getElementById("wsAppSel").value || "app";
  const meta = WS_APPS_META[app] || {};
  const workdir = meta.workdir || ("/opt/projects/" + app);
  if (!skipPreflight && action !== "git-sync" && meta.repo && !WS_PREFLIGHT.is_git) {
    WS_PENDING_ACTION = action;
    focusWsGuideStep(2);
    document.getElementById("wsGuideMsg").textContent = "ابتدا مخزن را با دکمه زیر Sync کنید تا اکشن اجرا شود:";
    return;
  }
  const r = await fetch("/api/passive-runner/run", {
    method: "POST", headers: {"Content-Type":"application/json"},
    body: JSON.stringify({workdir, action})
  });
  const el = document.getElementById("wsActionLog");
  el.style.display = "block";
  el.textContent = JSON.stringify(await r.json(), null, 2);
}
async function syncWsRepo() { await runWsAction("git-sync"); switchWsTab("actions"); }
function toast(msg, kind, detailTitle, detailText) {
  const stack = document.getElementById("toastStack");
  if (!stack) return;
  const el = document.createElement("div");
  el.className = "toast " + (kind || "");
  el.innerHTML = `<span>${msg}</span>`;
  if (detailText) {
    const b = document.createElement("button");
    b.className = "secondary sm"; b.textContent = "Logs";
    b.onclick = () => openLogDrawer(detailTitle || "Details", detailText);
    el.appendChild(b);
  }
  stack.appendChild(el);
  setTimeout(() => { el.remove(); }, 5200);
}
function openLogDrawer(title, content) {
  document.getElementById("logDrawerTitle").textContent = title || "Output";
  document.getElementById("logDrawerPre").textContent = typeof content === "string" ? content : JSON.stringify(content, null, 2);
  document.getElementById("drawerBackdrop").classList.add("open");
  document.getElementById("logDrawer").classList.add("open");
}
function closeLogDrawer() {
  document.getElementById("drawerBackdrop").classList.remove("open");
  document.getElementById("logDrawer").classList.remove("open");
}
function openCmdPalette() {
  document.getElementById("cmdPalette").classList.add("open");
  const inp = document.getElementById("cmdInput");
  inp.value = ""; inp.focus(); renderCmdList("");
}
function closeCmdPalette() { document.getElementById("cmdPalette").classList.remove("open"); }
function renderCmdList(q) {
  const s = (q || "").trim().toLowerCase();
  const cmds = [];
  Object.keys(WS_APPS_META || {}).slice(0, 15).forEach(n => {
    cmds.push({ label: `📦 Select App: ${n}`, hint: WS_APPS_META[n].repo || "app", run: () => { document.getElementById("wsAppSel").value = n; openPanel("workspace"); onWsAppChange(); } });
  });
  cmds.push(
    { label: "✨ Auto-Detect Stack for Current App", hint: "Action", run: () => autoDetectWsStack() },
    { label: "🧪 Deploy Current App to Test (k3s)", hint: "Action", run: () => quickWsDeploy("test") },
    { label: "🌐 Deploy Current App to Prod (k3s)", hint: "Action", run: () => quickWsDeploy("prod") },
    { label: "📱 Build Android APK", hint: "Build", run: () => runWsAction("android-apk") },
    { label: "↻ Sync Current Repo", hint: "Git", run: () => syncWsRepo() },
    { label: "🌓 Cycle Theme (Light / Dark / Ocean)", hint: "UI", run: () => cycleTheme() },
    { label: "📖 Open Docs Website", hint: "Docs", run: () => window.open("/docs/", "_blank") }
  );
  Object.keys(PANEL_TITLE_KEY || {}).forEach(pid => {
    const title = I18N[LANG][PANEL_TITLE_KEY[pid]] || pid;
    cmds.push({ label: `🧭 Go to: ${title}`, hint: pid, run: () => { if (pid !== "workspace" && DASH_MODE !== "advanced") toggleDashMode(); openPanel(pid); } });
  });
  const list = cmds.filter(c => !s || c.label.toLowerCase().includes(s) || c.hint.toLowerCase().includes(s)).slice(0, 14);
  const box = document.getElementById("cmdList");
  box.innerHTML = "";
  list.forEach(c => {
    const btn = document.createElement("button");
    btn.className = "cmd-item";
    btn.innerHTML = `<span>${c.label}</span><span style="font-size:11px;color:var(--muted)">${c.hint}</span>`;
    btn.onclick = () => { closeCmdPalette(); c.run(); };
    box.appendChild(btn);
  });
}
document.addEventListener("keydown", e => {
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") { e.preventDefault(); openCmdPalette(); }
  if (e.key === "Escape") { closeCmdPalette(); closeLogDrawer(); }
});
async function autoDetectWsStack() {
  const app = document.getElementById("wsAppSel")?.value || "";
  const meta = WS_APPS_META[app] || {};
  const wd = meta.workdir || ("/opt/projects/" + app);
  const r = await fetch("/api/workspace/detect?workdir=" + encodeURIComponent(wd));
  const d = await r.json();
  if (d.found) {
    if (document.getElementById("wsBuildFolder")) document.getElementById("wsBuildFolder").value = d.folder || ".";
    if (document.getElementById("wsSvcPort")) document.getElementById("wsSvcPort").value = d.port || 3000;
    toast(`✨ تشخیص شد: ${d.stack} (${d.folder})`, "ok", "Stack Auto-Detect", d);
  } else {
    toast("فایل پروژه روی سرور پیدا نشد — ابتدا Sync Repo را بزنید", "warn", "Auto-Detect", d);
  }
}
function renderWsAppCards() {
  const grid = document.getElementById("wsAppCardsGrid");
  if (!grid) return;
  const cur = document.getElementById("wsAppSel")?.value || "";
  const items = Object.values(WS_APPS_META || {}).slice(0, 6);
  grid.innerHTML = items.map(a => `
    <div class="app-card ${a.name === cur ? "selected" : ""}">
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px">
        <strong dir="ltr">${a.name}</strong>
        <button class="secondary sm" onclick="document.getElementById('wsAppSel').value='${a.name}';onWsAppChange()">انتخاب</button>
      </div>
      <div style="font-size:11.5px;color:var(--muted);margin-bottom:8px" dir="ltr">${a.repo || "custom"}</div>
      <div style="display:flex;gap:6px;flex-wrap:wrap">
        <button class="secondary sm" onclick="document.getElementById('wsAppSel').value='${a.name}';quickWsDeploy('test')">🧪 Test</button>
        <button class="secondary sm" onclick="document.getElementById('wsAppSel').value='${a.name}';quickWsDeploy('prod')">🌐 Prod</button>
        <button class="secondary sm" onclick="document.getElementById('wsAppSel').value='${a.name}';autoDetectWsStack()">✨ Detect</button>
      </div>
    </div>
  `).join("");
}
let WS_CUR_PROJ = null;
let WS_CUR_ENV = "dev";
let WS_CREATE_PROV = "github";
let WS_GH_CONNECTED = false;

function showWsLevel(lvl, env) {
  ["Home", "Create", "Project", "Resources"].forEach(n => {
    const el = document.getElementById("wsLevel" + n);
    if (el) el.style.display = (n.toLowerCase() === lvl) ? "block" : "none";
  });
  if (lvl === "project" && WS_CUR_PROJ) renderWsEnvCards();
  if (lvl === "resources") {
    if (env) WS_CUR_ENV = env;
    refreshServiceResources();
  }
}

function renderWsHome() {
  const grid = document.getElementById("wsHomeGrid");
  if (!grid) return;
  const q = (document.getElementById("wsHomeSearch")?.value || "").trim().toLowerCase();
  const addCard = `<div class="proj-home-card add-proj-card" onclick="openCreateProjectFlow()">
    <div style="font-size:32px;line-height:1">+</div>
    <strong>افزودن پروژه جدید</strong>
    <span style="font-size:12px;opacity:.85">GitHub · GitLab · فایل آرشیو · Docker</span>
  </div>`;
  const cards = Object.values(WS_APPS_META || {})
    .filter(p => !q || p.name.toLowerCase().includes(q) || (p.repo || "").toLowerCase().includes(q))
    .map(p => `<div class="proj-home-card" onclick="openProjectView('${p.name}')">
      <div style="display:flex;justify-content:space-between;align-items:center">
        <strong dir="ltr" style="font-size:15px">${p.name}</strong>
        <span class="pulse-dot ${p.live ? "live" : ""}"></span>
      </div>
      <div style="font-size:12px;color:var(--muted);margin:8px 0" dir="ltr">${p.repo || p.provider || "custom"}</div>
      <div style="display:flex;justify-content:space-between;align-items:center">
        <span class="badge">${p.source_type || "git"}</span>
        <span style="font-size:11.5px;color:var(--accent)">ورود به محیط‌ها ←</span>
      </div>
    </div>`).join("");
  grid.innerHTML = addCard + cards;
}

function openCreateProjectFlow() {
  showWsLevel("create");
  selectWsProvider("github");
}

function selectWsProvider(prov) {
  WS_CREATE_PROV = prov;
  ["github", "gitlab", "archive", "docker"].forEach(k => {
    const c = document.getElementById("provCard-" + k);
    if (c) c.classList.toggle("selected", k === prov);
  });
  const needAuth = (prov === "github" && !WS_GH_CONNECTED);
  document.getElementById("wsCreateAuthBox").style.display = needAuth ? "block" : "none";
  document.getElementById("wsAuthProvName").textContent = prov.toUpperCase();
  document.getElementById("wsNewProjRepo").style.display = (prov === "github" || prov === "gitlab") ? "block" : "none";
  document.getElementById("wsNewProjImg").style.display = (prov === "docker") ? "block" : "none";
  document.getElementById("wsNewProjZip").style.display = (prov === "archive") ? "block" : "none";
  const lbl = document.getElementById("wsNewProjSourceLbl");
  if (lbl) lbl.textContent = prov === "docker" ? "نام ایمیج Docker" : (prov === "archive" ? "فایل آرشیو سورس" : "مخزن سورس (Repository)");
}

async function authorizeWsProvider() {
  const token = document.getElementById("wsAuthTokInput").value.trim();
  if (!token) return;
  const r = await fetch("/api/github/token", { method:"POST", headers:{"Content-Type":"application/json"}, body: JSON.stringify({token}) });
  const d = await r.json();
  if (d.connected) {
    WS_GH_CONNECTED = true;
    document.getElementById("wsAuthTokInput").value = "";
    toast("✓ مجوز گیت‌هاب تایید شد", "ok");
    await syncGhRepos();
    await loadWsAll();
    selectWsProvider("github");
  } else {
    toast(d.error || "خطا در تایید مجوز", "err");
  }
}

let WS_NEW_ENV = "dev";
function selectWsNewEnv(env) {
  WS_NEW_ENV = env;
  ["dev", "test", "prod", "custom"].forEach(k => {
    document.getElementById("nsChip-" + k)?.classList.toggle("active", k === env);
  });
  const customEl = document.getElementById("wsNewProjCustomNs");
  if (customEl) {
    customEl.style.display = env === "custom" ? "" : "none";
    if (env === "custom") customEl.focus();
  }
}

async function createFullProject() {
  const name = (document.getElementById("wsNewProjName").value.trim() || (document.getElementById("wsNewProjRepo").value || "").split("/").pop() || "my-app").toLowerCase().replace(/[^a-z0-9-]+/g, "-");
  const repo = document.getElementById("wsNewProjRepo").value || "";
  const img = document.getElementById("wsNewProjImg").value.trim() || "nginx:alpine";
  const folder = document.getElementById("wsNewProjFolder").value.trim() || ".";
  let ns = WS_NEW_ENV;
  if (ns === "custom") {
    ns = (document.getElementById("wsNewProjCustomNs").value || "").trim().toLowerCase().replace(/[^a-z0-9-]+/g, "-").replace(/^-+|-+$/g, "");
    if (!ns) {
      toast("لطفاً نام فضای نام سفارشی را وارد کنید", "err");
      document.getElementById("wsNewProjCustomNs")?.focus();
      return;
    }
  }
  const payload = {
    name,
    source_type: WS_CREATE_PROV === "docker" ? "docker_image" : "git",
    source_config: WS_CREATE_PROV === "docker" ? { image: img, tag: "latest" } : { repo, ref: "main", subfolder: folder },
    target_type: "k8s",
    target_config: { namespace: ns, storage_size: "1Gi" },
    dry_run: true
  };
  const r = await fetch("/api/apps", { method:"POST", headers:{"Content-Type":"application/json"}, body: JSON.stringify(payload) });
  const d = await r.json();
  if (r.ok) {
    toast(`✓ پروژه ${name} در فضای نام ${ns} ساخته شد`, "ok");
    await loadWsAll();
    openProjectView(name);
  } else {
    toast(d.error || "خطا در ساخت پروژه", "err");
  }
}

function openProjectView(name) {
  WS_CUR_PROJ = WS_APPS_META[name] || { name, repo: "", namespace: "dev", workdir: "/opt/projects/" + name };
  document.getElementById("wsCurProjTitle").textContent = WS_CUR_PROJ.name;
  document.getElementById("wsCurProjRepo").textContent = WS_CUR_PROJ.repo || "custom";
  showWsLevel("project");
}

async function renderWsEnvCards() {
  const grid = document.getElementById("wsEnvCardsGrid");
  if (!grid || !WS_CUR_PROJ) return;
  const r = await fetch("/api/k8s/services?app=" + encodeURIComponent(WS_CUR_PROJ.name));
  const d = await r.json();
  const byNs = {};
  (d.services || []).forEach(s => { byNs[s.namespace] = s; });
  const envs = [
    { id: "dev", label: "توسعه (Development)" },
    { id: "test", label: "تست (Staging / Test)" },
    { id: "prod", label: "عملیات (Production)" }
  ];
  const known = new Set(envs.map(e => e.id));
  const extraNs = [];
  if (WS_CUR_PROJ.namespace && !known.has(WS_CUR_PROJ.namespace)) {
    known.add(WS_CUR_PROJ.namespace);
    extraNs.push({ id: WS_CUR_PROJ.namespace, label: `سفارشی (${WS_CUR_PROJ.namespace})` });
  }
  (d.services || []).forEach(s => {
    if (s.namespace && !known.has(s.namespace)) {
      known.add(s.namespace);
      extraNs.push({ id: s.namespace, label: `سفارشی (${s.namespace})` });
    }
  });
  const allEnvs = [...extraNs, ...envs];
  grid.innerHTML = allEnvs.map(e => {
    const s = byNs[e.id];
    const running = s && s.ready && s.phase === "Running";
    const isPrimary = WS_CUR_PROJ.namespace === e.id;
    return `<div class="proj-home-card env-card env-${e.id}" onclick="showWsLevel('resources','${e.id}')">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:6px">
        <strong>${e.label}</strong>
        <span style="display:flex;align-items:center;gap:6px">
          ${isPrimary ? '<span class="badge">اصلی</span>' : ''}
          <span class="pulse-dot ${running ? "live" : ""}"></span>
        </span>
      </div>
      <div style="font-size:12px;color:var(--muted);margin:8px 0">
        وضعیت: ${s ? `${s.phase} · CPU ${s.cpu} · RAM ${s.memory} · Disk ${s.pvc}` : "آماده استقرار"}
      </div>
      <div style="font-size:12px" dir="ltr">${s && s.domain ? s.domain : `${WS_CUR_PROJ.name}-${e.id}.example.com`}</div>
      <div style="margin-top:8px;font-size:12px;color:var(--accent)">مدیریت دیسک، CPU، حافظه ←</div>
    </div>`;
  }).join("");
}

function setResField(id, val) { document.getElementById(id).value = val; }
function setCpuPreset(req, lim) { document.getElementById("resCpuReq").value = req; document.getElementById("resCpuLim").value = lim; }
function setMemPreset(req, lim) { document.getElementById("resMemReq").value = req; document.getElementById("resMemLim").value = lim; }
function genResRandomDomain() {
  const n = (WS_CUR_PROJ?.name || "app").replace(/[^a-z0-9-]+/gi, "-").toLowerCase();
  const rnd = Math.random().toString(36).slice(2, 6);
  document.getElementById("resDomainInput").value = `${n}-${WS_CUR_ENV}-${rnd}.example.com`;
}
function copyResDomain() {
  const v = document.getElementById("resDomainInput").value.trim();
  if (v) { navigator.clipboard?.writeText("https://" + v); toast("لینک دامنه کپی شد", "ok"); }
}

async function refreshServiceResources() {
  if (!WS_CUR_PROJ) return;
  document.getElementById("wsResHeaderTitle").textContent = `${WS_CUR_PROJ.name} · محیط ${WS_CUR_ENV.toUpperCase()}`;
  const [kr, afr] = await Promise.all([
    fetch("/api/k8s/services?app=" + encodeURIComponent(WS_CUR_PROJ.name)),
    fetch("/api/artifacts")
  ]);
  const kd = await kr.json(), afd = await afr.json();
  const svc = (kd.services || []).find(s => s.namespace === WS_CUR_ENV);
  document.getElementById("wsResPodBadge").textContent = svc ? `${svc.phase} (↻${svc.restarts})` : "Not Deployed";
  document.getElementById("resCpuVal").textContent = svc ? `${svc.cpu} / ${document.getElementById("resCpuLim").value}` : "- / 500m";
  document.getElementById("resMemVal").textContent = svc ? `${svc.memory} / ${document.getElementById("resMemLim").value}` : "- / 512Mi";
  document.getElementById("resDiskVal").textContent = svc ? svc.pvc : document.getElementById("resDiskInput").value;
  if (svc && svc.domain) document.getElementById("resDomainInput").value = svc.domain;
  else if (!document.getElementById("resDomainInput").value) genResRandomDomain();
  const apkEl = document.getElementById("resApkLinks");
  const files = (afd.local || []).slice(0, 3);
  apkEl.innerHTML = files.map(f => `<a class="chip sm" href="/api/artifacts/download?file=${encodeURIComponent(f.name)}">⬇ ${f.name}</a>`).join("") || "خروجی APK موجود نیست.";
}

async function deployEnvService() {
  if (!WS_CUR_PROJ) return;
  const r = await fetch("/api/k8s/service/deploy", {
    method:"POST", headers:{"Content-Type":"application/json"},
    body: JSON.stringify({
      name: WS_CUR_PROJ.name, namespace: WS_CUR_ENV,
      image: document.getElementById("resImageInput").value.trim() || "nginx:alpine",
      port: Number(document.getElementById("resPortInput").value || 80),
      replicas: Number(document.getElementById("resRepInput").value || 1),
      domain: document.getElementById("resDomainInput").value.trim()
    })
  });
  const d = await r.json();
  toast(d.ok ? `✓ سرویس ${WS_CUR_PROJ.name} (${WS_CUR_ENV}) مستقر شد` : "خطا در دپلوی", d.ok ? "ok" : "err", "Deploy Output", d);
  refreshServiceResources();
}

async function applyK8sResources() {
  if (!WS_CUR_PROJ) return;
  const r = await fetch("/api/k8s/service/resources", {
    method:"POST", headers:{"Content-Type":"application/json"},
    body: JSON.stringify({
      name: WS_CUR_PROJ.name, namespace: WS_CUR_ENV,
      cpu_request: document.getElementById("resCpuReq").value.trim(),
      cpu_limit: document.getElementById("resCpuLim").value.trim(),
      memory_request: document.getElementById("resMemReq").value.trim(),
      memory_limit: document.getElementById("resMemLim").value.trim(),
      storage_size: document.getElementById("resDiskInput").value.trim()
    })
  });
  const d = await r.json();
  toast(d.ok ? "✓ محدودیت منابع اعمال شد" : (d.error || "خطا"), d.ok ? "ok" : "err", "Resources Update", d);
  refreshServiceResources();
}

async function ctrlResSvc(action) {
  if (!WS_CUR_PROJ) return;
  const r = await fetch("/api/k8s/service/control", {
    method:"POST", headers:{"Content-Type":"application/json"},
    body: JSON.stringify({ name: WS_CUR_PROJ.name, namespace: WS_CUR_ENV, action })
  });
  const d = await r.json();
  const txt = d.output || JSON.stringify(d, null, 2);
  if (action === "logs") openLogDrawer(`${WS_CUR_PROJ.name} (${WS_CUR_ENV}) Logs`, txt);
  else { toast(`${action}: ${WS_CUR_PROJ.name}`, d.ok ? "ok" : "err", action, txt); refreshServiceResources(); }
}

async function runResBuild(action) {
  if (!WS_CUR_PROJ) return;
  const r = await fetch("/api/passive-runner/run", {
    method:"POST", headers:{"Content-Type":"application/json"},
    body: JSON.stringify({ workdir: WS_CUR_PROJ.workdir, action })
  });
  const d = await r.json();
  toast(`▶ ${action} started`, d.ok ? "ok" : "err", action, d);
}
async function syncCurrentProject() {
  if (!WS_CUR_PROJ || !WS_CUR_PROJ.repo) return;
  const r = await fetch("/api/workspace/sync-repo", { method:"POST", headers:{"Content-Type":"application/json"}, body: JSON.stringify({repo: WS_CUR_PROJ.repo, workdir: WS_CUR_PROJ.workdir}) });
  const d = await r.json();
  toast(d.ok ? "✓ مخزن همگام‌سازی شد" : "خطا در Sync", d.ok ? "ok" : "err", "Sync", d);
}
async function autoDetectCurrentProject() {
  if (!WS_CUR_PROJ) return;
  const r = await fetch("/api/workspace/detect?workdir=" + encodeURIComponent(WS_CUR_PROJ.workdir));
  const d = await r.json();
  toast(d.found ? `✨ تشخیص شد: ${d.stack}` : "فایلی روی سرور یافت نشد", d.found ? "ok" : "warn", "Auto-Detect", d);
}
function refreshAll() { loadTenants(); loadPassive(); buildGhManifest(); loadGhStatus(); loadUsers(); loadStatus(); loadProjects(); loadArtifacts(); loadAiSettings(); loadWfTemplates(); loadMcWorkflows(); loadRepoWorkflows(); loadWizData(); loadMailSettings(); loadWsAll(); loadRunners(); }
applyPrefs();
applyDashMode();
openPanel(CURRENT_PANEL);
checkMe();
</script>
</body>
</html>"""

LOGIN_HTML = """<!doctype html><html lang="fa" dir="rtl"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>ورود | EasyCloud</title><style>body{margin:0;background:#0f172a;color:#e2e8f0;font-family:Tahoma;display:grid;place-items:center;min-height:100vh}.box{width:min(360px,calc(100% - 48px));background:#1e293b;border:1px solid #334155;border-radius:14px;padding:24px}input,button{box-sizing:border-box;width:100%;padding:12px;margin:8px 0;border-radius:7px;border:1px solid #475569;background:#0f172a;color:#e2e8f0}button{background:#0284c7;border:0;cursor:pointer;font-weight:bold}#err{color:#fca5a5}</style><div class="box"><h2>ورود به داشبورد</h2><form id="login"><input name="username" autocomplete="username" placeholder="نام کاربری" required><input name="password" type="password" autocomplete="current-password" placeholder="رمز عبور" required><button>ورود امن</button></form><div id="err"></div></div><script>document.getElementById('login').addEventListener('submit',async e=>{e.preventDefault();const f=new FormData(e.target);const r=await fetch('/api/auth/login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({username:f.get('username'),password:f.get('password')})});const d=await r.json();if(r.ok)location.reload();else document.getElementById('err').textContent=d.error||'ورود ناموفق بود';});</script></html>"""


def _read_gh_token() -> str:
    env_tok = os.environ.get("GITHUB_TOKEN", "").strip()
    if env_tok:
        return env_tok
    try:
        if GH_TOKEN_FILE.is_file():
            return GH_TOKEN_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        pass
    return ""


def _save_gh_token(tok: str) -> None:
    BASE_DIR.mkdir(parents=True, exist_ok=True)
    GH_TOKEN_FILE.write_text(tok.strip(), encoding="utf-8")
    try:
        os.chmod(GH_TOKEN_FILE, 0o600)
    except OSError:
        pass


class Handler(BaseHTTPRequestHandler):
    def current_user(self):
        cookie = SimpleCookie()
        try: cookie.load(self.headers.get("Cookie", ""))
        except Exception: return None
        item = cookie.get("dash_session")
        return get_session(item.value if item else None)

    def require(self, permission="read"):
        user = self.current_user()
        if not user:
            self.send_json(401, {"error": "Authentication required"})
            return None
        if not can(user, permission):
            self.send_json(403, {"error": "Permission denied"})
            return None
        return user

    def send_json(self, code: int, payload, headers=None):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        for name, value in (headers or {}).items(): self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length > 0 else b"{}"
        return json.loads(raw.decode("utf-8"))

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/api/auth/me":
            user = self.current_user()
            return self.send_json(200 if user else 401, {"user": user})
        user = self.current_user()
        if not user:
            if path == "/":
                body = LOGIN_HTML.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_json(401, {"error": "Authentication required"})
            return
        if not can(user, "read"):
            return self.send_json(403, {"error": "Permission denied"})
        if path == "/api/kubernetes/jobs":
            if not can(user, "deploy"): return self.send_json(403, {"error": "Permission denied"})
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            namespace = (qs.get("namespace") or [os.environ.get("MINICLOUD_BUILD_NAMESPACE", "builds")])[0]
            name = (qs.get("name") or [""])[0]
            try:
                if name:
                    job = k8s.get_job(name, namespace)
                    result = {"job": job}
                    if (qs.get("logs") or ["0"])[0] == "1":
                        result["logs"] = k8s.get_job_logs(name, namespace)
                    return self.send_json(200, result)
                return self.send_json(200, {"jobs": k8s.list_jobs(namespace)})
            except Exception as exc:
                return self.send_json(400, {"error": str(exc)[:500]})
        if path.startswith("/api/automation/") or path == "/api/automation":
            if not can(user, "projects:write"): return self.send_json(403, {"error": "Permission denied"})
            if path == "/api/automation/sources":
                return self.send_json(200, {"sources": git_sources.list_sources()})
            if path == "/api/automation/rules":
                return self.send_json(200, {"rules": repo_automation.list_rules()})
            if path == "/api/automation/runs":
                return self.send_json(200, {"runs": repo_automation.list_runs()})
            if path == "/api/automation/workflows":
                return self.send_json(200, {"workflows": workflow_service.list_workflows()})
            if path == "/api/automation/build-artifacts":
                if not object_storage.enabled():
                    return self.send_json(503, {"error": "Object storage is not configured"})
                items = object_storage.list_objects()
                for item in items:
                    item["download_url"] = object_storage.presign_get(
                        item["object_key"], expires_seconds=300
                    )
                return self.send_json(200, {"artifacts": items})
        if path == "/api/users":
            if not can(user, "users:write"): return self.send_json(403, {"error": "Permission denied"})
            return self.send_json(200, {"users": list_users()})
        if path == "/api/audit":
            if not can(user, "users:write"): return self.send_json(403, {"error": "Permission denied"})
            return self.send_json(200, {"events": list_audit()})
        if path == "/api/integrations":
            if not can(user, "settings:write"): return self.send_json(403, {"error": "Permission denied"})
            return self.send_json(200, {"integrations": list_integrations()})
        if path == "/api/runners":
            return self.send_json(200, {"runners": list_runners()})
        if path == "/api/tools":
            tool_registry.initialize()
            return self.send_json(200, {"tools": tool_registry.list_tools()})
        if path.startswith("/api/operations/"):
            op_id = path[len("/api/operations/"):].strip("/")
            if not op_id or "/" in op_id:
                return self.send_json(400, {"error": "Invalid operationId"})
            try:
                return self.send_json(200, {"operation": _get_gateway().get_operation(op_id, actor=user)})
            except AdapterError as exc:
                return self.send_json(_ERROR_STATUS.get(exc.code, 500), {"error": exc.to_dict()})
        if path == "/api/github/status":
            tok = _read_gh_token()
            if not tok:
                return self.send_json(200, {"ok": True, "connected": False, "reason": "no_token"})
            try:
                req = urllib.request.Request(
                    "https://api.github.com/user",
                    headers={"Authorization": f"Bearer {tok}", "Accept": "application/vnd.github+json", "User-Agent": "EasyCloud"},
                )
                with urllib.request.urlopen(req, timeout=8) as resp:
                    u = json.loads(resp.read().decode("utf-8"))
                return self.send_json(200, {"ok": True, "connected": True, "login": u.get("login", "")})
            except Exception as exc:
                return self.send_json(200, {"ok": True, "connected": False, "error": str(exc)[:200]})
        if path == "/api/k8s/services":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            app_f = (qs.get("app") or [""])[0]
            try:
                res = app_workspace.get_live_k8s_services(app_filter=app_f)
                return self.send_json(200, res)
            except Exception as exc:
                return self.send_json(200, {"ok": False, "services": [], "error": str(exc)[:200]})
        if path == "/api/status":
            return self.send_json(200, get_status())
        if path == "/api/git-orgs":
            return self.send_json(200, {
                "integrations": list_integrations(),
                "cached_repos": deploy_targets.list_cached_repos(REPOS_FILE),
            })
        if path.startswith("/api/git-orgs/") and path.endswith("/repos"):
            return self.send_json(200, {
                "repos": deploy_targets.list_cached_repos(REPOS_FILE),
                "source": "cache",
            })
        if path == "/api/github/repos/sync":
            if not can(user, "settings:write"): return self.send_json(403, {"error": "Permission denied"})
            tok = _read_gh_token()
            if not tok:
                return self.send_json(200, {"ok": False, "connected": False, "error": "no_token", "repo_count": len(load_repos())})
            res = deploy_targets.fetch_github_repos_with_fallback(tok, REPOS_FILE)
            repos = res.get("repos", [])
            return self.send_json(200, {"ok": res.get("source") == "github_api", "source": res.get("source"), "error": res.get("error"), "repo_count": len(repos), "repos": repos})
        if path == "/api/github/token":
            if not can(user, "settings:write"): return self.send_json(403, {"error": "Permission denied"})
            tok = str(data.get("token", "")).strip()
            if not tok:
                return self.send_json(400, {"ok": False, "connected": False, "error": "Token required"})
            _save_gh_token(tok)
            try:
                req = urllib.request.Request(
                    "https://api.github.com/user",
                    headers={"Authorization": f"Bearer {tok}", "Accept": "application/vnd.github+json", "User-Agent": "EasyCloud"},
                )
                with urllib.request.urlopen(req, timeout=8) as resp:
                    u = json.loads(resp.read().decode("utf-8"))
                return self.send_json(200, {"ok": True, "connected": True, "login": u.get("login", "")})
            except Exception as exc:
                return self.send_json(200, {"ok": True, "connected": False, "error": str(exc)[:200]})
        if path == "/api/k8s/service/resources":
            if not can(user, "deploy"): return self.send_json(403, {"error": "Permission denied"})
            name = re.sub(r"[^a-z0-9-]+", "-", str(data.get("name", "")).lower()).strip("-")
            ns = re.sub(r"[^a-z0-9-]+", "-", str(data.get("namespace", "default")).lower()).strip("-") or "default"
            if not name:
                return self.send_json(400, {"ok": False, "error": "Service name required"})
            cpu_req = str(data.get("cpu_request", "100m")).strip() or "100m"
            cpu_lim = str(data.get("cpu_limit", "500m")).strip() or "500m"
            mem_req = str(data.get("memory_request", "128Mi")).strip() or "128Mi"
            mem_lim = str(data.get("memory_limit", "512Mi")).strip() or "512Mi"
            rc, out, err = app_workspace._kubectl_raw([
                "set", "resources", "-n", ns, f"deployment/{name}",
                f"--requests=cpu={cpu_req},memory={mem_req}",
                f"--limits=cpu={cpu_lim},memory={mem_lim}",
            ])
            return self.send_json(200 if rc == 0 else 500, {"ok": rc == 0, "output": out or err})
        if path == "/api/k8s/service/control":
            if not can(user, "deploy"): return self.send_json(403, {"error": "Permission denied"})
            try:
                res = app_workspace.control_k8s_service(
                    str(data.get("name", "")),
                    str(data.get("namespace", "default")),
                    str(data.get("action", "")),
                    data.get("replicas"),
                )
                return self.send_json(200 if res.get("ok") else 500, res)
            except ValueError as exc:
                return self.send_json(400, {"ok": False, "error": str(exc)})
        if path == "/api/k8s/service/deploy":
            if not can(user, "deploy"): return self.send_json(403, {"error": "Permission denied"})
            name = re.sub(r"[^a-z0-9-]+", "-", str(data.get("name", "")).lower()).strip("-")
            if not name:
                return self.send_json(400, {"ok": False, "error": "Service name required"})
            ns = re.sub(r"[^a-z0-9-]+", "-", str(data.get("namespace", "dev")).lower()).strip("-") or "dev"
            domain = str(data.get("domain", "")).strip().lower()
            try:
                app = app_service.create_app(
                    name=name,
                    source_type="docker_image",
                    source_config={"image": str(data.get("image") or "nginx:alpine"), "tag": "latest"},
                    domain=domain,
                    target_type="k8s",
                    target_config={"namespace": ns, "storage_size": str(data.get("storage_size") or "1Gi")},
                )
                res = deploy_targets.deploy_app(app["id"], dry_run=bool(data.get("dry_run", True)))
                return self.send_json(200, {"ok": True, "app": app, "deploy": res})
            except Exception as exc:
                return self.send_json(400, {"ok": False, "error": str(exc)})
        if path == "/api/apps":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            tid = qs.get("tenant_id", [None])[0]
            ttype = qs.get("target_type", [None])[0]
            return self.send_json(200, {
                "apps": app_service.list_apps(tenant_id=int(tid) if tid else None, target_type=ttype)
            })
        if path.startswith("/api/apps/"):
            aid = path[len("/api/apps/"):].strip("/")
            app = app_service.get_app(aid)
            if not app:
                return self.send_json(404, {"error": "App not found"})
            return self.send_json(200, {"app": app})
        if path == "/api/projects":
            return self.send_json(200, {"projects": load_projects(), "repos": load_repos()})
        if path == "/api/ai-settings":
            env = read_ai_env()
            mcp_status = cmd("systemctl is-active easycloud-host-mcp", timeout=2) or "inactive"
            n8n_status = cmd("docker inspect -f '{{.State.Status}}' ai-automation-n8n-1", timeout=2) or "stopped"
            return self.send_json(200, {
                "mcp_url": "https://cloud.example.com/mcp",
                "n8n_url": "https://cloud.example.com/n8n/",
                "mcp_status": mcp_status,
                "n8n_status": n8n_status,
                "mcp_token_configured": bool(env.get("MCP_API_TOKEN", "")),
            })
        if path == "/api/agent/providers":
            agent_db.initialize()
            return self.send_json(200, {"providers": agent_db.list_providers(), "env_fallback": bool(agent_db.resolve_provider())})
        if path == "/api/agent/sessions":
            agent_db.initialize()
            return self.send_json(200, {"sessions": agent_db.list_sessions(user["username"])})
        if path.startswith("/api/agent/sessions/") and path.endswith("/stream"):
            agent_db.initialize()
            sid = path[len("/api/agent/sessions/"):-len("/stream")].strip("/")
            sess = agent_db.get_session(sid, user["username"])
            if not sess:
                return self.send_json(404, {"error": "Session not found"})
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            q = agent_orchestrator.subscribe(sid)
            try:
                init_payload = json.dumps({"status": sess["status"]})
                self.wfile.write(f"event: status\ndata: {init_payload}\n\n".encode("utf-8"))
                self.wfile.flush()
                while True:
                    try:
                        item = q.get(timeout=15)
                        data_str = json.dumps(item["data"], ensure_ascii=False, default=str)
                        self.wfile.write(f"event: {item['event']}\ndata: {data_str}\n\n".encode("utf-8"))
                        self.wfile.flush()
                    except queue.Empty:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                agent_orchestrator.unsubscribe(sid, q)
            return
        if path.startswith("/api/agent/sessions/"):
            agent_db.initialize()
            sid = path[len("/api/agent/sessions/"):].strip("/")
            detail = agent_db.get_session_detail(sid, user["username"])
            if not detail:
                return self.send_json(404, {"error": "Session not found"})
            return self.send_json(200, detail)
        if path == "/api/artifacts":
            ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
            local = [
                {"name": f.name, "size": f.stat().st_size}
                for f in sorted(ARTIFACTS_DIR.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True)
                if f.is_file() and f.name != "github-artifacts.json"
            ]
            gh_file = ARTIFACTS_DIR / "github-artifacts.json"
            gh = json.loads(gh_file.read_text(encoding="utf-8")) if gh_file.exists() else []
            return self.send_json(200, {"local": local, "github": gh})
        if path == "/api/artifacts/download":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            fname = (qs.get("file") or [""])[0]
            if not SAFE_NAME.match(fname) or fname == "github-artifacts.json":
                return self.send_json(400, {"error": "Invalid filename"})
            fpath = ARTIFACTS_DIR / fname
            if not fpath.is_file():
                return self.send_json(404, {"error": "File not found"})
            data = fpath.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.android.package-archive" if fname.endswith(".apk") else "application/octet-stream")
            self.send_header("Content-Disposition", f'attachment; filename="{fname}"')
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        body = HTML.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        data = self.read_json()
        if path == "/api/build-jobs":
            import hmac
            expected = os.environ.get("MINICLOUD_JOB_API_TOKEN", "")
            supplied = self.headers.get("Authorization", "")
            supplied = supplied[7:] if supplied.startswith("Bearer ") else ""
            if not expected or not hmac.compare_digest(supplied, expected):
                return self.send_json(401, {"error": "Invalid build API token"})
            try:
                source_id = str(data.get("source_id", ""))
                commit_sha = str(data.get("commit_sha", ""))
                snapshot = source_snapshots.create_snapshot(
                    source_id, commit_sha, owner="kestra-build"
                )
                if not snapshot.get("shared_object"):
                    return self.send_json(503, {"error": "Shared object storage is not configured"})
                job = k8s.create_android_build_job(
                    str(data.get("job_name") or ("android-" + commit_sha[:12])),
                    str(data.get("namespace") or os.environ.get("MINICLOUD_BUILD_NAMESPACE", "builds")),
                    os.environ["MINICLOUD_ANDROID_BUILDER_IMAGE"], snapshot,
                    object_storage_secret_name=os.environ["MINICLOUD_BUILD_OBJECT_STORE_SECRET"],
                    source_id=source_id,
                )
                return self.send_json(202, {"ok": True, "snapshot": {
                    "artifact_id": snapshot["artifact_id"], "commit_sha": commit_sha,
                    "sha256": snapshot["sha256"],
                }, "job": {
                    "name": job.get("name"), "namespace": job.get("namespace"),
                    "status": job.get("status"),
                }})
            except Exception as exc:
                return self.send_json(400, {"error": str(exc)[:500]})
        if path == "/api/auth/login":
            result = create_session(str(data.get("username", "")), str(data.get("password", "")))
            if not result:
                audit(None, "login_failed", str(data.get("username", "")), self.client_address[0])
                return self.send_json(401, {"error": "نام کاربری یا رمز عبور نادرست است"})
            token, user, expires = result
            audit(user, "login", "dashboard", self.client_address[0])
            secure = "; Secure" if self.headers.get("X-Forwarded-Proto", "").lower() == "https" else ""
            cookie = "dash_session=" + token + "; HttpOnly; SameSite=Strict; Path=/; Max-Age=" + str(max(0, expires - int(__import__("time").time()))) + secure
            return self.send_json(200, {"ok": True, "user": user}, {"Set-Cookie": cookie})
        if path == "/api/auth/logout":
            user = self.current_user()
            revoke_session(self._session_token())
            audit(user, "logout", "dashboard", self.client_address[0])
            return self.send_json(200, {"ok": True}, {"Set-Cookie": "dash_session=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0"})
        user = self.require("read")
        if not user: return
        if path == "/api/kubernetes/apps":
            if not can(user, "deploy"): return self.send_json(403, {"error": "Permission denied"})
            try:
                result = k8s.apply_application(
                    str(data.get("name", "")), str(data.get("namespace", "apps")),
                    str(data.get("image", "")), int(data.get("port", 0)),
                    replicas=int(data.get("replicas", 1)), host=data.get("host"),
                    service_port=int(data.get("service_port", data.get("port", 0))),
                    ingress_class=os.environ.get("MINICLOUD_INGRESS_CLASS"),
                    tls_secret=data.get("tls_secret"),
                    readiness_path=data.get("readiness_path", "/health"),
                )
                audit(user, "kubernetes_app_applied", result["name"], self.client_address[0])
                return self.send_json(202, result)
            except Exception as exc:
                return self.send_json(400, {"error": str(exc)[:500]})
        if path in ("/api/kubernetes/apps/rollout", "/api/kubernetes/apps/rollback", "/api/kubernetes/apps/delete"):
            if not can(user, "deploy"): return self.send_json(403, {"error": "Permission denied"})
            try:
                name, namespace = str(data.get("name", "")), str(data.get("namespace", "apps"))
                if path.endswith("/rollout"):
                    result = k8s.rollout_status(name, namespace)
                elif path.endswith("/rollback"):
                    result = k8s.rollback_deployment(name, namespace)
                else:
                    result = k8s.delete_application(name, namespace)
                audit(user, "kubernetes_" + path.rsplit("/", 1)[-1], name, self.client_address[0])
                return self.send_json(200, {"result": result})
            except Exception as exc:
                return self.send_json(400, {"error": str(exc)[:500]})
        if path.startswith("/api/automation/"):
            if not can(user, "projects:write"): return self.send_json(403, {"error": "Permission denied"})
            try:
                if path == "/api/automation/sources":
                    item = git_sources.add_source(
                        str(data.get("name", "")), str(data.get("clone_url", "")),
                        str(data.get("ref", "main")),
                    )
                    audit(user, "git_source_created", item["id"], self.client_address[0])
                    return self.send_json(201, {"source": item})
                if path == "/api/automation/workflows/kestra":
                    item = workflow_service.register_kestra(
                        str(data.get("name", "")), str(data.get("namespace", "")),
                        str(data.get("flow_id", "")),
                    )
                    audit(user, "kestra_workflow_registered", item["id"], self.client_address[0])
                    return self.send_json(201, {"workflow": item})
                if path == "/api/automation/rules":
                    item = repo_automation.add_rule(
                        str(data.get("source_id", "")), str(data.get("name", "")),
                        str(data.get("workflow_id", "")), data.get("include"), data.get("exclude"),
                    )
                    audit(user, "repository_rule_created", item["id"], self.client_address[0])
                    return self.send_json(201, {"rule": item})
                if path == "/api/automation/sync":
                    source_id = data.get("source_id")
                    if source_id:
                        synced = git_sources.sync_source(str(source_id))
                        result = {"source_id": source_id, "sync": synced,
                                  "automations": repo_automation.process_sync_result(synced)}
                        return self.send_json(200, result)
                    return self.send_json(200, {"results": repo_automation.poll_all_sources()})
                if path == "/api/automation/build-android":
                    snapshot = source_snapshots.create_snapshot(
                        str(data.get("source_id", "")), str(data.get("commit_sha", "")),
                        owner=str(user.get("username", "")),
                    )
                    if not snapshot.get("shared_object"):
                        return self.send_json(503, {"error": "Shared object storage is not configured"})
                    job = k8s.create_android_build_job(
                        str(data.get("job_name", "")), str(data.get("namespace", "")),
                        os.environ["MINICLOUD_ANDROID_BUILDER_IMAGE"], snapshot,
                        object_storage_secret_name=os.environ["MINICLOUD_BUILD_OBJECT_STORE_SECRET"],
                        source_id=str(data.get("source_id", "")),
                    )
                    audit(user, "android_build_submitted", job.get("name", ""), self.client_address[0])
                    return self.send_json(202, {"ok": True, "snapshot": {
                        "artifact_id": snapshot["artifact_id"], "commit_sha": snapshot["commit_sha"],
                        "sha256": snapshot["sha256"], "size_bytes": snapshot["size_bytes"],
                    }, "job": {"name": job.get("name"), "namespace": job.get("namespace")}})
            except Exception as exc:
                return self.send_json(400, {"error": str(exc)[:500]})
        if path == "/api/users":
            if not can(user, "users:write"): return self.send_json(403, {"error": "Permission denied"})
            try:
                created = create_user(str(data.get("username", "")), str(data.get("password", "")), str(data.get("role", "viewer")), str(data.get("display_name", "")))
                audit(user, "user_created", created["username"], self.client_address[0])
                return self.send_json(201, {"user": created})
            except Exception as exc: return self.send_json(400, {"error": str(exc)})
        if path.startswith("/api/tools/"):
            parts = [p for p in path.split("/") if p]
            # /api/tools/<toolId>/operations/<capabilityId>
            if len(parts) == 5 and parts[2] == "operations":
                tool_id, cap_id = parts[3], parts[4]
                try:
                    op = _get_gateway().invoke(
                        tool_id,
                        cap_id,
                        data.get("input") if isinstance(data.get("input"), dict) else data,
                        actor=user,
                        project_id=data.get("projectId"),
                        idempotency_key=self.headers.get("Idempotency-Key") or data.get("idempotencyKey"),
                        approval_granted=bool(data.get("approvalGranted", False)),
                        async_mode=bool(data.get("async", False)),
                        diagnostic_mode=bool(data.get("diagnostic", False)),
                    )
                    status_code = 202 if op.get("status") in {"queued", "running"} else 200
                    return self.send_json(status_code, {"operation": op})
                except AdapterError as exc:
                    return self.send_json(_ERROR_STATUS.get(exc.code, 500), {"error": exc.to_dict()})
            # /api/tools/<toolId>/connections/test
            if len(parts) == 5 and parts[2] == "connections" and parts[4] == "test":
                tool_id = parts[3]
                try:
                    return self.send_json(200, {"health": _get_gateway().test_connection(tool_id, actor=user)})
                except AdapterError as exc:
                    return self.send_json(_ERROR_STATUS.get(exc.code, 500), {"error": exc.to_dict()})
        if path.startswith("/api/operations/") and path.endswith("/cancel"):
            parts = [p for p in path.split("/") if p]
            if len(parts) == 4 and parts[3] == "cancel":
                op_id = parts[2]
                try:
                    return self.send_json(200, {"operation": _get_gateway().cancel_operation(op_id, actor=user)})
                except AdapterError as exc:
                    return self.send_json(_ERROR_STATUS.get(exc.code, 500), {"error": exc.to_dict()})
        if path == "/api/integrations":
            if not can(user, "settings:write"): return self.send_json(403, {"error": "Permission denied"})
            try:
                item = add_integration(str(data.get("provider","")), str(data.get("name","")), str(data.get("token","")), str(data.get("base_url","")))
                audit(user, "integration_created", item["provider"] + ":" + item["name"], self.client_address[0])
                return self.send_json(201, {"integration": item})
            except Exception as exc:
                return self.send_json(400, {"error": str(exc)})
        if path == "/api/runners":
            if not can(user, "settings:write"): return self.send_json(403, {"error": "Permission denied"})
            try:
                item = add_runner(str(data.get("name","")), int(data.get("integration_id",0)), str(data.get("repo","")), str(data.get("workflow","")), str(data.get("ref","main")))
                audit(user, "runner_created", item["name"], self.client_address[0])
                return self.send_json(201, {"runner": item})
            except Exception as exc:
                return self.send_json(400, {"error": str(exc)})
        if path == "/api/runners/dispatch":
            if not can(user, "deploy"): return self.send_json(403, {"error": "Permission denied"})
            try:
                result = dispatch_runner(int(data.get("runner_id",0)), data.get("inputs",{}))
                audit(user, "runner_dispatched", result["runner"], self.client_address[0])
                return self.send_json(200, result)
            except Exception as exc:
                return self.send_json(400, {"error": str(exc)})
        if path == "/api/ai-settings/rotate-mcp-token":
            if not can(user, "settings:write"): return self.send_json(403, {"error": "Permission denied"})
            import secrets
            env = read_ai_env()
            new_tok = secrets.token_hex(32)
            env["MCP_API_TOKEN"] = new_tok
            write_ai_env(env)
            rc, out = run_cmd(["systemctl", "restart", "easycloud-host-mcp"])
            audit(user, "mcp_token_rotated", "easycloud-host-mcp", self.client_address[0])
            return self.send_json(200 if rc == 0 else 500, {"ok": rc == 0, "mcp_api_token": new_tok if rc == 0 else None, "output": out})
        if path == "/api/ai-settings/n8n-action":
            if not can(user, "settings:write"): return self.send_json(403, {"error": "Permission denied"})
            act = data.get("action")
            if act == "restart": rc, out = run_cmd(["docker", "compose", "restart", "n8n"], cwd=str(AI_COMPOSE_DIR))
            elif act == "logs": rc, out = run_cmd(["docker", "compose", "logs", "--tail=60", "n8n"], cwd=str(AI_COMPOSE_DIR))
            else: return self.send_json(400, {"error": "Invalid action"})
            audit(user, "n8n_" + act, "n8n", self.client_address[0])
            return self.send_json(200 if rc == 0 else 500, {"ok": rc == 0, "output": out})
        projects = load_projects()
        if path in ("/api/projects", "/api/services") and not can(user, "projects:write"):
            return self.send_json(403, {"error": "Permission denied"})
        if path in ("/api/services/deploy", "/api/services/action") and not can(user, "deploy"):
            return self.send_json(403, {"error": "Permission denied"})

        if path == "/api/apps":
            if not can(user, "projects:write"):
                return self.send_json(403, {"error": "Permission denied"})
            try:
                app = app_service.create_app(
                    name=data.get("name", ""),
                    display_name=data.get("display_name", ""),
                    tenant_id=int(data.get("tenant_id") or 1),
                    source_type=data.get("source_type", "git"),
                    source_config=data.get("source_config") or {},
                    domain=data.get("domain", ""),
                    tls_enabled=bool(data.get("tls_enabled", True)),
                    runtime_config=data.get("runtime_config") or {},
                    target_type=data.get("target_type", "vm_compose"),
                    target_config=data.get("target_config") or {},
                    workflows=data.get("workflows") or [],
                )
                wf_store = minicloud_workflows.MiniCloudWorkflowStore(BASE_DIR / "storage")
                attach = deploy_targets.attach_app_workflows_and_secrets(
                    app,
                    workflow_store=wf_store,
                    templates_dir=BASE_DIR / "workflow-templates",
                    secrets_map=data.get("secrets") or {},
                )
                deploy_res = None
                if data.get("deploy_now"):
                    deploy_res = deploy_targets.deploy_app(app["id"], dry_run=bool(data.get("dry_run", True)))
                return self.send_json(201, {"ok": True, "app": app_service.get_app(app["id"]), "attachments": attach, "deploy": deploy_res})
            except Exception as exc:
                return self.send_json(400, {"ok": False, "error": str(exc)})
        if path.startswith("/api/apps/") and path.endswith("/deploy"):
            if not can(user, "deploy"):
                return self.send_json(403, {"error": "Permission denied"})
            aid = path[len("/api/apps/"):-len("/deploy")].strip("/")
            try:
                res = deploy_targets.deploy_app(aid, dry_run=bool(data.get("dry_run", True)))
                return self.send_json(200, res)
            except Exception as exc:
                return self.send_json(400, {"ok": False, "error": str(exc)})
        if path == "/api/projects":
            name = str(data.get("name", "")).strip()
            if not name:
                return self.send_json(400, {"error": "Project name required"})
            proj = {
                "id": uuid.uuid4().hex[:8],
                "name": name,
                "slug": re.sub(r"[^a-zA-Z0-9._-]+", "-", name.lower()).strip("-") or "project",
                "description": str(data.get("description", "")).strip(),
                "services": [],
            }
            projects.append(proj)
            save_projects(projects)
            return self.send_json(200, proj)

        if path == "/api/services":
            pid = data.get("projectId")
            name = str(data.get("name", "")).strip()
            repo = str(data.get("repo", "")).strip()
            branch = str(data.get("branch", "main")).strip() or "main"
            port = str(data.get("port", "")).strip()
            if not SAFE_NAME.match(name) or not SAFE_REPO.match(repo) or not SAFE_NAME.match(branch):
                return self.send_json(400, {"error": "Invalid service name, repo, or branch"})
            for p in projects:
                if p["id"] == pid:
                    svc = {
                        "id": uuid.uuid4().hex[:8],
                        "name": name,
                        "repo": repo,
                        "branch": branch,
                        "port": port,
                        "deployPath": f"/opt/projects/{p['slug']}/{name}",
                        "lastStatus": "configured",
                    }
                    p.setdefault("services", []).append(svc)
                    save_projects(projects)
                    return self.send_json(200, svc)
            return self.send_json(404, {"error": "Project not found"})

        if path in ("/api/services/deploy", "/api/services/action"):
            pid = data.get("projectId")
            sid = data.get("serviceId")
            svc = next((s for p in projects if p["id"] == pid for s in p.get("services", []) if s["id"] == sid), None)
            if not svc:
                return self.send_json(404, {"error": "Service not found"})
            dpath = Path(svc["deployPath"])
            dpath.mkdir(parents=True, exist_ok=True)

            if path == "/api/services/deploy":
                repo_url = f"https://github.com/{svc['repo']}.git"
                if (dpath / ".git").exists():
                    rc, out = run_cmd(["git", "fetch", "origin", svc["branch"]], cwd=str(dpath))
                    if rc == 0:
                        rc, out2 = run_cmd(["git", "checkout", svc["branch"]], cwd=str(dpath))
                        out += "\n" + out2
                    if rc == 0:
                        rc, out3 = run_cmd(["git", "pull", "--ff-only", "origin", svc["branch"]], cwd=str(dpath))
                        out += "\n" + out3
                else:
                    rc, out = run_cmd(["git", "clone", "--branch", svc["branch"], "--depth", "1", repo_url, str(dpath)])
                if rc == 0:
                    compose = next((f for f in ["compose.yaml", "docker-compose.yml"] if (dpath / f).exists()), None)
                    if compose:
                        rc, out2 = run_cmd(["docker", "compose", "-f", compose, "up", "-d", "--build", "--remove-orphans"], cwd=str(dpath))
                        out += "\n" + out2
                svc["lastStatus"] = "running" if rc == 0 else "error"
                save_projects(projects)
                return self.send_json(200 if rc == 0 else 500, {"ok": rc == 0, "output": out})

            action = data.get("action")
            compose = next((f for f in ["compose.yaml", "docker-compose.yml"] if (dpath / f).exists()), None)
            if not compose:
                return self.send_json(400, {"output": "No compose.yaml or docker-compose.yml found in " + str(dpath)})
            if action == "restart":
                rc, out = run_cmd(["docker", "compose", "-f", compose, "restart"], cwd=str(dpath))
            elif action == "stop":
                rc, out = run_cmd(["docker", "compose", "-f", compose, "stop"], cwd=str(dpath))
            elif action == "logs":
                rc, out = run_cmd(["docker", "compose", "-f", compose, "logs", "--tail=80"], cwd=str(dpath))
            else:
                return self.send_json(400, {"error": "Unsupported action"})
            return self.send_json(200 if rc == 0 else 500, {"ok": rc == 0, "output": out})

        return self.send_json(404, {"error": "Not found"})

    def do_DELETE(self):
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        user = self.require("read")
        if not user: return
        if parsed.path == "/api/integrations":
            if not can(user, "settings:write"): return self.send_json(403, {"error": "Permission denied"})
            iid = int((qs.get("id") or ["0"])[0] or 0)
            ok = remove_integration(iid)
            if ok: audit(user, "integration_deleted", str(iid), self.client_address[0])
            return self.send_json(200 if ok else 404, {"ok": ok})
        if parsed.path == "/api/runners":
            if not can(user, "settings:write"): return self.send_json(403, {"error": "Permission denied"})
            rid = int((qs.get("id") or ["0"])[0] or 0)
            ok = remove_runner(rid)
            if ok: audit(user, "runner_deleted", str(rid), self.client_address[0])
            return self.send_json(200 if ok else 404, {"ok": ok})
        if parsed.path == "/api/users":
            if not can(user, "users:write"): return self.send_json(403, {"error": "Permission denied"})
            uid = int((qs.get("id") or ["0"])[0] or 0)
            if uid == user["id"]: return self.send_json(400, {"error": "You cannot disable your own account"})
            ok = update_user(uid, is_active=False)
            if ok: audit(user, "user_disabled", str(uid), self.client_address[0])
            return self.send_json(200 if ok else 404, {"ok": ok})
        if parsed.path in ("/api/projects", "/api/services") and not can(user, "projects:write"):
            return self.send_json(403, {"error": "Permission denied"})
        if parsed.path == "/api/artifacts" and not can(user, "artifacts:write"):
            return self.send_json(403, {"error": "Permission denied"})
        if parsed.path == "/api/agent/providers":
            if not can(user, "settings:write"): return self.send_json(403, {"error": "Permission denied"})
            agent_db.initialize()
            pid = int((qs.get("id") or ["0"])[0] or 0)
            ok = agent_db.delete_provider(pid)
            return self.send_json(200 if ok else 404, {"ok": ok})
        if parsed.path.startswith("/api/agent/sessions/"):
            agent_db.initialize()
            sid = parsed.path[len("/api/agent/sessions/"):].strip("/")
            ok = agent_db.delete_session(sid, user["username"])
            return self.send_json(200 if ok else 404, {"ok": ok})
        projects = load_projects()
        if parsed.path.startswith("/api/apps/"):
            if not can(user, "projects:write"):
                return self.send_json(403, {"error": "Permission denied"})
            aid = parsed.path[len("/api/apps/"):].strip("/")
            return self.send_json(200, {"ok": app_service.delete_app(aid)})
        if parsed.path == "/api/projects":
            pid = (qs.get("id") or [""])[0]
            projects = [p for p in projects if p["id"] != pid]
            save_projects(projects)
            return self.send_json(200, {"ok": True})
        if parsed.path == "/api/services":
            pid = (qs.get("projectId") or [""])[0]
            sid = (qs.get("serviceId") or [""])[0]
            for p in projects:
                if p["id"] == pid:
                    p["services"] = [s for s in p.get("services", []) if s["id"] != sid]
            save_projects(projects)
            return self.send_json(200, {"ok": True})
        if parsed.path == "/api/artifacts":
            fname = (qs.get("file") or [""])[0]
            if not SAFE_NAME.match(fname) or fname == "github-artifacts.json":
                return self.send_json(400, {"error": "Invalid filename"})
            fpath = ARTIFACTS_DIR / fname
            if fpath.is_file():
                fpath.unlink()
            return self.send_json(200, {"ok": True})
        return self.send_json(404, {"error": "Not found"})

    def _session_token(self):
        cookie = SimpleCookie()
        try: cookie.load(self.headers.get("Cookie", ""))
        except Exception: return None
        item = cookie.get("dash_session")
        return item.value if item else None

    def log_message(self, *args):
        pass

if __name__ == "__main__":
    initialize_auth_db()
    initialize_integrations_db()
    agent_db.initialize()
    service_store.initialize()
    service_artifacts.initialize()
    repo_automation.initialize()
    bind_host = os.environ.get("EASYCLOUD_HOST", "127.0.0.1")
    bind_port = int(os.environ.get("EASYCLOUD_PORT", "8090"))
    ThreadingHTTPServer((bind_host, bind_port), Handler).serve_forever()
