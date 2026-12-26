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
from service_modules import apps as app_service, automation as repo_automation, artifacts as service_artifacts, deploy_targets, git_sources, kubernetes as k8s, minicloud_workflows, object_storage, source_snapshots, store as service_store, workflows as workflow_service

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

BASE_DIR = Path("/opt/apps/server-dashboard")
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
<html lang="fa" dir="rtl">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>Iran VPS Dashboard</title>
<link rel="preconnect" href="https://cdn.jsdelivr.net" />
<link href="https://cdn.jsdelivr.net/gh/rastikerdar/vazirmatn@v33.003/Vazirmatn-font-face.css" rel="stylesheet" />
<link href="https://cdn.jsdelivr.net/gh/rastikerdar/shabnam-font@v5.0.1/dist/font-face.css" rel="stylesheet" />
<link href="https://cdn.jsdelivr.net/gh/rastikerdar/sahel-font@v3.4.0/dist/font-face.css" rel="stylesheet" />
<style>
  :root { --dash-font: "Vazirmatn", "IRANSans", Tahoma, system-ui, sans-serif; }
  body { font-family: var(--dash-font); background:#0f172a; color:#e2e8f0; margin:0; padding:24px; }
  h1 { margin:0 0 6px; font-size:22px; }
  .sub { color:#94a3b8; font-size:13px; margin-bottom:20px; }
  .grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(280px,1fr)); gap:16px; margin-bottom:16px; }
  .card { background:#1e293b; border:1px solid #334155; border-radius:10px; padding:16px; margin-bottom:16px; }
  .card h2 { margin:0 0 12px; font-size:16px; color:#38bdf8; }
  table { width:100%; border-collapse:collapse; font-size:13px; }
  td, th { text-align:right; padding:6px 8px; border-bottom:1px solid #334155; }
  .ok { color:#4ade80; font-weight:600; }
  .warn { color:#fbbf24; font-weight:600; }
  .err { color:#f87171; font-weight:600; }
  a { color:#7dd3fc; text-decoration:none; }
  input, select, button { background:#0f172a; color:#e2e8f0; border:1px solid #475569; border-radius:6px; padding:6px 10px; font-size:13px; }
  button { background:#0284c7; border-color:#0284c7; cursor:pointer; font-weight:600; }
  button.secondary { background:#334155; border-color:#475569; }
  button.danger { background:#b91c1c; border-color:#b91c1c; }
  .row { display:flex; flex-wrap:wrap; gap:8px; align-items:center; margin-bottom:10px; }
  .proj { border:1px solid #334155; border-radius:8px; padding:12px; margin-bottom:12px; background:#0f172a; }
  pre { background:#020617; padding:10px; border-radius:6px; overflow:auto; max-height:220px; font-size:12px; direction:ltr; text-align:left; }
</style>
</head>
<body>
  <div class="row" style="justify-content:space-between;align-items:center">
    <div>
      <h1 id="titleTxt">داشبورد مدیریت پروژه‌ها، سرویس‌ها و GitHub Actions</h1>
      <div class="sub" id="meta">...</div>
    </div>
    <div class="row">
      <select id="langSel" onchange="setLang(this.value)">
        <option value="fa">فارسی (FA)</option>
        <option value="en">English (EN)</option>
      </select>
      <select id="fontSel" onchange="setFont(this.value)">
        <option value="Vazirmatn">فونت وزیرمتن (Vazirmatn)</option>
        <option value="Shabnam">فونت شبنم (Shabnam)</option>
        <option value="Sahel">فونت ساحل (Sahel)</option>
        <option value="IRANSans">ایران‌سنس (IRANSans / System)</option>
        <option value="Tahoma">تاهوما (Tahoma)</option>
        <option value="system-ui">System UI</option>
      </select>
    </div>
  </div>
  <div class="grid">
    <div class="card"><h2>منابع سرور</h2><table id="sys"></table></div>
    <div class="card"><h2>سرویس‌ها</h2><table id="svcs"></table></div>
    <div class="card"><h2>آمادگی کلاستر Kubernetes</h2><table id="k8s"></table></div>
  </div>

  <div class="card">
    <h2>مدیریت پروژه‌ها و استقرار از GitHub</h2>
    <div class="row">
      <input id="newProjName" placeholder="نام پروژه (مثلاً Eshghaye Sevomi)" />
      <input id="newProjDesc" placeholder="توضیح کوتاه" />
      <button onclick="addProject()">+ ساخت پروژه</button>
    </div>
    <div id="projects"></div>
    <pre id="deployLog" style="display:none"></pre>
  </div>

  <div class="card">
    <h2>تنظیمات MCP / n8n و کلیدهای دسترسی</h2>
    <div id="aiSettingsBox">در حال بارگذاری...</div>
  </div>
  <div class="card">
    <h2>فایل‌های APK و Draftها (دانلود با دسترسی مجاز)</h2>
    <table id="localArtifacts"></table>
    <h3 style="font-size:14px;margin:14px 0 6px;color:#cbd5e1">GitHub Actions Artifacts & Releases</h3>
    <table id="ghArtifacts"></table>
  </div>
  <div class="card" id="automationCard">
    <h2>اتوماسیون مخزن، گردش‌کار و Build اندروید</h2>
    <div class="row">
      <input id="gitSourceName" placeholder="نام منبع Git" />
      <input id="gitCloneUrl" placeholder="HTTPS / SSH clone URL" dir="ltr" style="min-width:280px" />
      <input id="gitSourceRef" value="main" placeholder="Branch / Ref" dir="ltr" />
      <button onclick="createGitSource()">افزودن مخزن</button>
      <button class="secondary" onclick="syncGitSources()">همگام‌سازی و اجرای Ruleها</button>
    </div>
    <div class="row">
      <select id="automationSource"></select>
      <select id="automationWorkflow"></select>
      <input id="automationRuleName" placeholder="نام Rule" />
      <input id="automationInclude" value="**" placeholder="Include (comma separated)" dir="ltr" />
      <input id="automationExclude" placeholder="Exclude (comma separated)" dir="ltr" />
      <button onclick="createAutomationRule()">ساخت Rule</button>
    </div>
    <div class="row">
      <input id="kestraWorkflowName" placeholder="نام Workflow" />
      <input id="kestraNamespace" value="mini_cloud.builds" placeholder="Kestra namespace" dir="ltr" />
      <input id="kestraFlowId" value="android_apk_build" placeholder="Kestra flow ID" dir="ltr" />
      <button onclick="registerKestraWorkflow()">اتصال Workflow از Kestra</button>
    </div>
    <div class="row">
      <select id="buildSource"></select>
      <input id="buildCommit" placeholder="Full commit SHA" dir="ltr" style="min-width:300px" />
      <input id="buildJobName" placeholder="نام Job (اختیاری)" dir="ltr" />
      <input id="buildNamespace" value="builds" placeholder="Kubernetes namespace" dir="ltr" />
      <button onclick="submitAndroidBuild()">Build APK</button>
    </div>
    <div class="row">
      <input id="jobStatusName" placeholder="Kubernetes Job name (اختیاری)" dir="ltr" />
      <input id="jobStatusNamespace" value="builds" placeholder="Namespace" dir="ltr" />
      <button class="secondary" onclick="loadKubernetesJobs()">وضعیت و Logهای Job</button>
    </div>
    <div class="row">
      <input id="k8sAppName" placeholder="نام سرویس" dir="ltr" />
      <input id="k8sNamespace" value="apps" placeholder="Namespace" dir="ltr" />
      <input id="k8sImage" placeholder="image:tag یا image@sha256" dir="ltr" style="min-width:280px" />
      <input id="k8sPort" type="number" value="8080" placeholder="Container port" />
      <input id="k8sHost" placeholder="دامنه اختیاری" dir="ltr" />
      <input id="k8sHealthPath" value="/health" placeholder="Readiness path" dir="ltr" />
      <input id="k8sReplicas" type="number" value="1" min="1" max="20" />
      <button onclick="deployKubernetesApp()">Deploy Kubernetes Service</button>
    </div>
    <div id="automationMessage" class="sub">برای استفاده از Build، Object Storage و Kubernetes باید پیکربندی شده باشند.</div>
    <pre id="automationState">در حال بارگذاری...</pre>
  </div>
  <div class="card" id="usersCard">
    <h2>مدیریت کاربران و سطح دسترسی</h2>
    <div class="row">
      <input id="userName" placeholder="نام کاربری" autocomplete="off" />
      <input id="userDisplay" placeholder="نام نمایشی" />
      <input id="userPassword" type="password" placeholder="رمز عبور (حداقل ۱۲ کاراکتر)" />
      <select id="userRole"><option value="viewer">Viewer — فقط مشاهده</option><option value="operator">Operator — عملیات و استقرار</option><option value="admin">Admin — مدیریت کامل</option></select>
      <button onclick="createDashboardUser()">افزودن کاربر</button>
    </div>
    <table id="usersTable"></table>
    <div id="usersMessage" class="sub"></div>
  </div>
  <div class="card" id="runnersCard">
    <h2>اتصال GitHub / GitLab و مدیریت Action Runners</h2>
    <p class="sub">توکن‌ها به‌صورت رمزنگاری‌شده در دیتابیس ذخیره می‌شوند و پس از ثبت دوباره نمایش داده نمی‌شوند.</p>
    <h3 style="font-size:14px;color:#cbd5e1">اتصال حساب ارائه‌دهنده</h3>
    <div class="row">
      <select id="provider"><option value="github">GitHub</option><option value="gitlab">GitLab</option></select>
      <input id="integrationName" placeholder="نام اتصال (مثلاً Sherafat GitHub)" />
      <input id="integrationToken" type="password" placeholder="Personal Access Token" autocomplete="off" />
      <input id="integrationBase" placeholder="GitLab URL (اختیاری: https://gitlab.com)" dir="ltr" />
      <button onclick="createIntegration()">اتصال و اعتبارسنجی</button>
    </div>
    <table id="integrationsTable"></table>
    <h3 style="font-size:14px;color:#cbd5e1;margin-top:18px">تعریف Action Runner</h3>
    <div class="row">
      <input id="runnerName" placeholder="نام Runner" />
      <select id="runnerIntegration"></select>
      <input id="runnerRepo" placeholder="owner/repo یا GitLab project path / ID" dir="ltr" />
      <input id="runnerWorkflow" placeholder="GitHub workflow.yml (برای GitLab: pipeline)" dir="ltr" />
      <input id="runnerRef" value="main" placeholder="branch / ref" dir="ltr" />
      <button onclick="createRunner()">ثبت Runner</button>
    </div>
    <table id="runnersTable"></table>
    <div id="runnerMessage" class="sub"></div>
  </div>
  <div class="card"><h2>کانتینرهای Docker</h2><table id="docker"></table></div>
  <div class="card"><h2>آخرین وضعیت GitHub Actions</h2><div id="actions"></div></div>
  </div>

  <div id="agenticView" style="display:none">
    <div class="agent-layout">
      <div class="agent-panel">
        <div class="row" style="justify-content:space-between;margin:0">
          <strong id="agSessionsTitle">نشست‌های هوشمند</strong>
          <button onclick="createNewAgentSession()">+ جدید</button>
        </div>
        <select id="agProviderSel" style="width:100%"></select>
        <button class="secondary" onclick="openProviderModal()" id="agProviderCfgBtn">تنظیمات مدل AI</button>
        <div id="agSessionsList" style="display:flex;flex-direction:column;gap:6px;overflow-y:auto;max-height:52vh"></div>
      </div>

      <div class="agent-panel">
        <div class="row" style="justify-content:space-between;margin:0">
          <strong id="agWorkspaceTitle">فرماندهی ابری MCP</strong>
          <span id="agStatusBadge" class="sub" style="margin:0">idle</span>
        </div>
        <div class="row" id="agChips" style="margin:0"></div>
        <div class="agent-stream" id="agStream"></div>
        <div class="row" style="margin:0">
          <input id="agPromptInput" style="flex:1" placeholder="دستور مدیریت سرور، Kubernetes، استقرار یا ساخت APK..." onkeydown="if(event.key==='Enter')sendAgentPrompt()" />
          <button onclick="sendAgentPrompt()" id="agSendBtn">ارسال</button>
          <button class="danger" onclick="cancelAgentTurn()" id="agCancelBtn" style="display:none">توقف</button>
        </div>
      </div>

      <div class="agent-panel">
        <div class="row" style="justify-content:space-between;margin:0">
          <strong id="agInspectorTitle">وضعیت لحظه‌ای کلاستر و MCP</strong>
          <button class="secondary" onclick="refreshInspector()">↻</button>
        </div>
        <div id="agInspectorBody" class="sub" style="font-size:12px;line-height:1.7">...</div>
      </div>
    </div>
  </div>

  <div id="aiProviderModal" class="modal-backdrop">
    <div class="modal-card">
      <div class="row" style="justify-content:space-between">
        <h2 style="margin:0;color:#38bdf8">تنظیمات ارائه‌دهنده LLM</h2>
        <button class="secondary" onclick="closeProviderModal()">✕</button>
      </div>
      <div class="row" style="margin-top:10px">
        <input id="provName" placeholder="Name (e.g. OpenAI / Local Ollama)" style="flex:1" />
        <select id="provType">
          <option value="openai">OpenAI / Compatible</option>
          <option value="anthropic">Anthropic</option>
          <option value="gemini">Google Gemini</option>
          <option value="ollama">Ollama (Local)</option>
        </select>
      </div>
      <div class="row">
        <input id="provModel" placeholder="Model (e.g. gpt-4o-mini, claude-3-5-sonnet-latest, gemini-2.5-flash)" style="flex:1" dir="ltr" />
      </div>
      <div class="row">
        <input id="provBaseUrl" placeholder="Base URL (optional)" style="flex:1" dir="ltr" />
      </div>
      <div class="row">
        <input id="provApiKey" type="password" placeholder="API Key (encrypted in SQLite)" style="flex:1" dir="ltr" />
      </div>
      <div class="row">
        <button onclick="saveProvider()">ذخیره</button>
        <button class="secondary" onclick="testDraftProvider()">تست اتصال</button>
        <span id="provMsg" class="sub" style="margin:0"></span>
      </div>
      <table id="provTable" style="margin-top:10px"></table>
    </div>
  </div>

<script>
const I18N = {
  fa: {
    title: "داشبورد مدیریت پروژه‌ها، سرویس‌ها و GitHub Actions",
    res: "منابع سرور", svcs: "سرویس‌ها", k8s: "آمادگی کلاستر Kubernetes",
    projTitle: "مدیریت پروژه‌ها و استقرار از GitHub",
    addProj: "+ ساخت پروژه", delProj: "حذف پروژه", addSvc: "+ افزودن سرویس",
    docker: "کانتینرهای Docker", actions: "آخرین وضعیت GitHub Actions",
    noCont: "کانتینری در حال اجرا نیست"
  },
  en: {
    title: "Iran VPS — Projects, Services & GitHub Actions",
    res: "Server Resources", svcs: "Services", k8s: "Kubernetes Readiness",
    projTitle: "Projects & GitHub Repository Deploy",
    addProj: "+ Add Project", delProj: "Delete Project", addSvc: "+ Add Service",
    docker: "Docker Containers", actions: "Latest GitHub Actions",
    noCont: "No containers running"
  }
};
let LANG = localStorage.getItem("dash_lang") || "fa";
let FONT = localStorage.getItem("dash_font") || "Vazirmatn";
function applyPrefs() {
  document.documentElement.lang = LANG;
  document.documentElement.dir = LANG === "fa" ? "rtl" : "ltr";
  document.getElementById("langSel").value = LANG;
  document.getElementById("fontSel").value = FONT;
  document.documentElement.style.setProperty("--dash-font", `"${FONT}", "Vazirmatn", Tahoma, system-ui, sans-serif`);
  const t = I18N[LANG];
  document.getElementById("titleTxt").textContent = t.title;
  const h2s = document.querySelectorAll(".card h2");
  if (h2s.length >= 6) {
    h2s[0].textContent = t.res; h2s[1].textContent = t.svcs; h2s[2].textContent = t.k8s;
    h2s[3].textContent = t.projTitle; h2s[4].textContent = t.docker; h2s[5].textContent = t.actions;
  }
}
function setLang(v) { LANG = v; localStorage.setItem("dash_lang", v); applyPrefs(); loadProjects(); }
function setFont(v) { FONT = v; localStorage.setItem("dash_font", v); applyPrefs(); }
applyPrefs();
let REPOS = [];
const badge = v => {
  if (v === true || v === 'active' || v === 'success' || v === 'running') return `<span class="ok">${v}</span>`;
  if (v === 'failure' || v === 'inactive' || v === false) return `<span class="err">${v}</span>`;
  return `<span class="warn">${v ?? '-'}</span>`;
};

async function loadStatus() {
  const r = await fetch('/api/status');
  const d = await r.json();
  document.getElementById('meta').textContent = `Host: ${d.host} | Uptime: ${d.uptime} | Load: ${d.load} | Actions: ${d.actions.source}`;
  document.getElementById('sys').innerHTML = `
    <tr><td>RAM</td><td>${d.memory_mb.used || '-'} / ${d.memory_mb.total || '-'} MB</td></tr>
    <tr><td>Disk /</td><td>${d.disk_root.used || '-'} / ${d.disk_root.size || '-'} (${d.disk_root.pct || '-'})</td></tr>`;
  document.getElementById('svcs').innerHTML = Object.entries(d.services).map(([k,v]) => `<tr><td>${k}</td><td>${badge(v)}</td></tr>`).join('');
  document.getElementById('k8s').innerHTML = Object.entries(d.k8s_readiness).map(([k,v]) => `<tr><td>${k}</td><td>${badge(v)}</td></tr>`).join('');
  document.getElementById('docker').innerHTML = d.containers.length
    ? '<tr><th>نام</th><th>Image</th><th>وضعیت</th><th>پورت‌ها</th></tr>' + d.containers.map(c => `<tr><td>${c.Names}</td><td>${c.Image}</td><td>${badge(c.State)} (${c.Status})</td><td dir="ltr">${c.Ports||'-'}</td></tr>`).join('')
    : '<tr><td>کانتینری در حال اجرا نیست</td></tr>';
  document.getElementById('actions').innerHTML = Object.entries(d.actions.repos || {}).map(([repo, runs]) =>
    `<h3 style="font-size:14px;margin:12px 0 6px;color:#cbd5e1" dir="ltr">${repo}</h3><table><tr><th>Workflow</th><th>Branch</th><th>Status</th><th>Conclusion</th></tr>` +
    (runs || []).map(x => `<tr><td dir="ltr"><a href="${x.url||'#'}" target="_blank">${x.name}</a></td><td dir="ltr">${x.headBranch||'-'}</td><td>${badge(x.status)}</td><td>${badge(x.conclusion)}</td></tr>`).join('') + '</table>'
  ).join('');
}

async function loadProjects() {
  const r = await fetch('/api/projects');
  const d = await r.json();
  REPOS = d.repos || [];
  const opts = REPOS.map(x => `<option value="${x.repo}">${x.repo} (${x.defaultBranch})</option>`).join('');
  document.getElementById('projects').innerHTML = (d.projects || []).map(p => `
    <div class="proj">
      <div class="row" style="justify-content:space-between">
        <div><strong>${p.name}</strong> <span style="color:#94a3b8;font-size:12px">${p.description||''}</span></div>
        <button class="danger" onclick="delProject('${p.id}')">حذف پروژه</button>
      </div>
      <div class="row">
        <input id="svcName-${p.id}" placeholder="نام سرویس (مثلاً api)" />
        <select id="svcRepo-${p.id}" style="max-width:300px" dir="ltr">${opts}</select>
        <input id="svcBranch-${p.id}" value="main" style="width:90px" dir="ltr" placeholder="branch" />
        <input id="svcPort-${p.id}" value="3000" style="width:75px" dir="ltr" placeholder="port" />
        <button onclick="addService('${p.id}')">+ افزودن سرویس</button>
      </div>
      <table>
        <tr><th>سرویس</th><th>مخزن GitHub</th><th>Branch</th><th>مسیر روی سرور</th><th>وضعیت</th><th>عملیات</th></tr>
        ${(p.services||[]).map(s => `
          <tr>
            <td><strong>${s.name}</strong> (:${s.port||'-'})</td>
            <td dir="ltr">${s.repo}</td>
            <td dir="ltr">${s.branch}</td>
            <td dir="ltr">${s.deployPath}</td>
            <td>${badge(s.lastStatus || 'ready')}</td>
            <td>
              <button onclick="deploySvc('${p.id}','${s.id}')">Deploy</button>
              <button class="secondary" onclick="svcAct('${p.id}','${s.id}','restart')">Restart</button>
              <button class="secondary" onclick="svcAct('${p.id}','${s.id}','stop')">Stop</button>
              <button class="secondary" onclick="svcAct('${p.id}','${s.id}','logs')">Logs</button>
              <button class="danger" onclick="delSvc('${p.id}','${s.id}')">حذف</button>
            </td>
          </tr>
        `).join('')}
      </table>
    </div>
  `).join('');
}

async function addProject() {
  const name = document.getElementById('newProjName').value.trim();
  const description = document.getElementById('newProjDesc').value.trim();
  if (!name) return;
  await fetch('/api/projects', { method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({name, description}) });
  document.getElementById('newProjName').value = '';
  document.getElementById('newProjDesc').value = '';
  loadProjects();
}
async function delProject(id) {
  await fetch('/api/projects?id=' + encodeURIComponent(id), { method:'DELETE' });
  loadProjects();
}
async function addService(pid) {
  const name = document.getElementById('svcName-'+pid).value.trim();
  const repo = document.getElementById('svcRepo-'+pid).value;
  const branch = document.getElementById('svcBranch-'+pid).value.trim() || 'main';
  const port = document.getElementById('svcPort-'+pid).value.trim();
  if (!name || !repo) return;
  await fetch('/api/services', { method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({projectId:pid, name, repo, branch, port}) });
  loadProjects();
}
async function delSvc(pid, sid) {
  await fetch(`/api/services?projectId=${encodeURIComponent(pid)}&serviceId=${encodeURIComponent(sid)}`, { method:'DELETE' });
  loadProjects();
}
function showLog(txt) {
  const el = document.getElementById('deployLog');
  el.style.display = 'block';
  el.textContent = txt;
}
async function deploySvc(pid, sid) {
  showLog('Deploying...');
  const r = await fetch('/api/services/deploy', { method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({projectId:pid, serviceId:sid}) });
  const d = await r.json();
  showLog(d.output || JSON.stringify(d, null, 2));
  loadProjects(); loadStatus();
}
async function svcAct(pid, sid, action) {
  showLog(`Running ${action}...`);
  const r = await fetch('/api/services/action', { method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({projectId:pid, serviceId:sid, action}) });
  const d = await r.json();
  showLog(d.output || JSON.stringify(d, null, 2));
  loadStatus();
}

async function loadArtifacts() {
  const r = await fetch('/api/artifacts');
  const d = await r.json();
  const fmtSize = b => b > 1048576 ? (b/1048576).toFixed(1)+' MB' : (b > 1024 ? (b/1024).toFixed(1)+' KB' : b+' B');
  document.getElementById('localArtifacts').innerHTML = (d.local || []).length
    ? '<tr><th>فایل</th><th>حجم</th><th>عملیات</th></tr>' + d.local.map(f =>
        `<tr><td dir="ltr">${f.name}</td><td>${fmtSize(f.size)}</td><td><a href="/api/artifacts/download?file=${encodeURIComponent(f.name)}"><button>Download</button></a> <button class="danger" onclick="delArt('${f.name}')">حذف</button></td></tr>`
      ).join('')
    : '<tr><td>فایلی روی سرور نیست</td></tr>';
  document.getElementById('ghArtifacts').innerHTML = (d.github || []).length
    ? '<tr><th>مخزن</th><th>نام</th><th>حجم</th><th>لینک گیت‌هاب</th></tr>' + d.github.map(g =>
        `<tr><td dir="ltr">${g.repo}</td><td dir="ltr">${g.name}</td><td>${g.size_bytes ? fmtSize(g.size_bytes) : '-'}</td><td><a href="${g.run_url}" target="_blank">مشاهده / دانلود در GitHub</a></td></tr>`
      ).join('')
    : '<tr><td>موردی یافت نشد</td></tr>';
}
async function delArt(name) {
  await fetch('/api/artifacts?file=' + encodeURIComponent(name), { method: 'DELETE' });
  loadArtifacts();
}
let AI_TOKEN = "";
let SHOW_TOKEN = false;
async function loadAiSettings() {
  const r = await fetch('/api/ai-settings');
  const d = await r.json();
  AI_TOKEN = "";
  const masked = d.mcp_token_configured ? "•••••••••••• (configured)" : "-";
  const cfg = JSON.stringify({
    mcpServers: {
      "easycloud-host": {
        url: d.mcp_url,
        headers: { Authorization: "Bearer " + (SHOW_TOKEN ? AI_TOKEN : "<YOUR_MCP_TOKEN>") }
      }
    }
  }, null, 2);
  document.getElementById('aiSettingsBox').innerHTML = `
    <table>
      <tr><td>وضعیت MCP Server</td><td>${badge(d.mcp_status)}</td></tr>
      <tr><td>آدرس MCP</td><td dir="ltr"><code>${d.mcp_url}</code></td></tr>
      <tr><td>کلید دسترسی (Bearer Token)</td><td dir="ltr">
        <code>${masked}</code>
        <button class="danger" onclick="rotateMcpToken()">ساخت کلید جدید</button>
      </td></tr>
      <tr><td>وضعیت n8n</td><td>${badge(d.n8n_status)} — <a href="${d.n8n_url}" target="_blank"><button>باز کردن n8n</button></a>
        <button class="secondary" onclick="n8nAct('restart')">Restart n8n</button>
        <button class="secondary" onclick="n8nAct('logs')">Logs n8n</button>
      </td></tr>
    </table>
    <div style="margin-top:10px;font-size:12px;color:#94a3b8">کانفیگ اتصال برای Claude / Gemini / Cursor / Antigravity:</div>
    <pre>${cfg}</pre>
    <pre id="aiActLog" style="display:none"></pre>
  `;
}
async function rotateMcpToken() {
  if (!confirm('کلید قبلی MCP از کار می‌افتد. کلید جدید ساخته شود؟')) return;
  const r = await fetch('/api/ai-settings/rotate-mcp-token', { method: 'POST' });
  const d = await r.json();
  if (r.ok && d.mcp_api_token) alert('کلید جدید فقط همین یک‌بار نمایش داده می‌شود. آن را در محل امن ذخیره کنید:\\n\\n' + d.mcp_api_token);
  else alert(d.error || d.output || 'Token rotation failed');
  loadAiSettings();
}
async function n8nAct(action) {
  const r = await fetch('/api/ai-settings/n8n-action', { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify({action}) });
  const d = await r.json();
  const el = document.getElementById('aiActLog');
  if (el) { el.style.display = 'block'; el.textContent = d.output || JSON.stringify(d); }
  loadAiSettings();
}
function safeText(v) { return String(v ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }
async function loadIntegrationsAndRunners() {
  const card = document.getElementById('runnersCard');
  const [ir, rr] = await Promise.all([fetch('/api/integrations'), fetch('/api/runners')]);
  if (!rr.ok) { card.style.display = 'none'; return; }
  const idata = ir.ok ? await ir.json() : {integrations:[]}, rdata = await rr.json();
  const integrations = idata.integrations || [], runners = rdata.runners || [];
  if (!ir.ok) {
    document.getElementById('provider').parentElement.style.display='none';
    document.getElementById('integrationsTable').style.display='none';
    document.getElementById('runnerIntegration').parentElement.style.display='none';
  }
  document.getElementById('integrationsTable').innerHTML = '<tr><th>Provider</th><th>Connection</th><th>API Base</th><th>عملیات</th></tr>' +
    integrations.map(x => '<tr><td>'+safeText(x.provider)+'</td><td>'+safeText(x.name)+'</td><td dir="ltr">'+safeText(x.base_url)+'</td><td><button class="danger" onclick="deleteIntegration('+x.id+')">حذف اتصال</button></td></tr>').join('');
  document.getElementById('runnerIntegration').innerHTML = integrations.map(x => '<option value="'+x.id+'">'+safeText(x.provider+' · '+x.name)+'</option>').join('');
  document.getElementById('runnersTable').innerHTML = '<tr><th>Runner</th><th>Provider</th><th>Repository / Project</th><th>Workflow</th><th>Ref</th><th>عملیات</th></tr>' +
    runners.map(x => '<tr><td>'+safeText(x.name)+'</td><td>'+safeText(x.provider)+'</td><td dir="ltr">'+safeText(x.repo)+'</td><td dir="ltr">'+safeText(x.workflow)+'</td><td dir="ltr">'+safeText(x.ref)+'</td><td><button onclick="dispatchRunner('+x.id+')">Run</button> <button class="danger" onclick="deleteRunner('+x.id+')">حذف</button></td></tr>').join('');
}
async function createIntegration() {
  const provider=document.getElementById('provider').value, name=document.getElementById('integrationName').value.trim();
  const token=document.getElementById('integrationToken').value, base_url=document.getElementById('integrationBase').value.trim();
  const r=await fetch('/api/integrations',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({provider,name,token,base_url})});
  const d=await r.json(); document.getElementById('runnerMessage').textContent=r.ok?'اتصال با موفقیت اعتبارسنجی و ذخیره شد.':(d.error||'خطا در اتصال');
  if(r.ok){document.getElementById('integrationToken').value='';document.getElementById('integrationName').value='';loadIntegrationsAndRunners();}
}
async function createRunner() {
  const body={name:document.getElementById('runnerName').value.trim(),integration_id:Number(document.getElementById('runnerIntegration').value),repo:document.getElementById('runnerRepo').value.trim(),workflow:document.getElementById('runnerWorkflow').value.trim(),ref:document.getElementById('runnerRef').value.trim()};
  const r=await fetch('/api/runners',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}),d=await r.json();
  document.getElementById('runnerMessage').textContent=r.ok?'Runner ثبت شد.':(d.error||'خطا در ثبت Runner');
  if(r.ok){document.getElementById('runnerName').value='';loadIntegrationsAndRunners();}
}
async function dispatchRunner(id) {
  if(!confirm('این workflow/pipeline اجرا شود؟')) return;
  const r=await fetch('/api/runners/dispatch',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({runner_id:id,inputs:{}})}),d=await r.json();
  document.getElementById('runnerMessage').textContent=r.ok?'درخواست اجرا ارسال شد؛ وضعیت نهایی را در '+d.provider+' بررسی کنید.':(d.error||'اجرای Runner ناموفق بود');
}
async function deleteIntegration(id) {
  if(!confirm('اتصال و Runnerهای وابسته حذف شوند؟'))return;
  const r=await fetch('/api/integrations?id='+id,{method:'DELETE'});const d=await r.json();
  document.getElementById('runnerMessage').textContent=r.ok?'اتصال حذف شد.':(d.error||'خطا');loadIntegrationsAndRunners();
}
async function deleteRunner(id) {
  if(!confirm('Runner حذف شود؟'))return;
  const r=await fetch('/api/runners?id='+id,{method:'DELETE'});const d=await r.json();
  document.getElementById('runnerMessage').textContent=r.ok?'Runner حذف شد.':(d.error||'خطا');loadIntegrationsAndRunners();
}
async function loadUsers() {
  const card = document.getElementById('usersCard');
  const r = await fetch('/api/users');
  if (r.status === 403 || r.status === 401) { card.style.display = 'none'; return; }
  const d = await r.json();
  document.getElementById('usersTable').innerHTML = '<tr><th>نام کاربری</th><th>نام نمایشی</th><th>نقش</th><th>وضعیت</th><th>آخرین ورود</th><th>عملیات</th></tr>' +
    (d.users || []).map(u => '<tr><td dir="ltr">'+u.username+'</td><td>'+u.display_name+'</td><td>'+u.role+'</td><td>'+(u.is_active?'فعال':'غیرفعال')+'</td><td>'+(u.last_login_at?new Date(u.last_login_at*1000).toLocaleString():'—')+'</td><td>'+(u.is_active?'<button class="danger" onclick="disableDashboardUser('+u.id+')">غیرفعال‌سازی</button>':'—')+'</td></tr>').join('');
}
async function createDashboardUser() {
  const username = document.getElementById('userName').value.trim();
  const display_name = document.getElementById('userDisplay').value.trim();
  const password = document.getElementById('userPassword').value;
  const role = document.getElementById('userRole').value;
  const r = await fetch('/api/users',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({username,display_name,password,role})});
  const d = await r.json();
  document.getElementById('usersMessage').textContent = r.ok ? 'کاربر ایجاد شد.' : (d.error || 'خطا در ایجاد کاربر');
  if (r.ok) { document.getElementById('userName').value=''; document.getElementById('userDisplay').value=''; document.getElementById('userPassword').value=''; loadUsers(); }
}
async function disableDashboardUser(id) {
  if (!confirm('این حساب غیرفعال و تمام نشست‌های آن باطل شود؟')) return;
  const r = await fetch('/api/users?id='+encodeURIComponent(id),{method:'DELETE'});
  const d = await r.json();
  document.getElementById('usersMessage').textContent = r.ok ? 'دسترسی کاربر لغو شد.' : (d.error || 'خطا');
  loadUsers();
}
\nasync function loadAutomation() {
  const box=document.getElementById('automationState');
  try {
    const [s,r,w,h,a]=await Promise.all([
      fetch('/api/automation/sources'),fetch('/api/automation/rules'),
      fetch('/api/automation/workflows'),fetch('/api/automation/runs'),
      fetch('/api/automation/build-artifacts')
    ]);
    if([s,r,w,h].some(x=>!x.ok)){box.textContent='دسترسی لازم نیست یا API آماده نیست.';return;}
    const [sd,rd,wd,hd,ad]=await Promise.all([
      s.json(),r.json(),w.json(),h.json(),a.ok?a.json():Promise.resolve({artifacts:[]})
    ]);
    const sourceOptions=(sd.sources||[]).map(x=>new Option(x.name+' · '+x.ref,x.id));
    const workflowOptions=(wd.workflows||[]).map(x=>new Option(x.name+' · '+x.engine,x.id));
    for(const id of ['automationSource','buildSource']){
      const el=document.getElementById(id);el.replaceChildren(...sourceOptions.map(o=>o.cloneNode(true)));
    }
    const wf=document.getElementById('automationWorkflow');wf.replaceChildren(...workflowOptions);
    box.textContent=JSON.stringify({sources:sd.sources,rules:rd.rules,workflows:wd.workflows,recent_runs:hd.runs,build_artifacts:ad.artifacts},null,2);
  } catch(e){box.textContent=String(e);}
}
async function automationPost(path,payload){
  const r=await fetch(path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
  const d=await r.json();document.getElementById('automationMessage').textContent=r.ok?'عملیات ثبت شد.':(d.error||'خطا');
  if(r.ok)loadAutomation();return d;
}
async function createGitSource(){
  await automationPost('/api/automation/sources',{
    name:document.getElementById('gitSourceName').value,
    clone_url:document.getElementById('gitCloneUrl').value,
    ref:document.getElementById('gitSourceRef').value||'main'
  });
}
async function createAutomationRule(){
  const split=id=>document.getElementById(id).value.split(',').map(x=>x.trim()).filter(Boolean);
  await automationPost('/api/automation/rules',{
    source_id:document.getElementById('automationSource').value,
    workflow_id:document.getElementById('automationWorkflow').value,
    name:document.getElementById('automationRuleName').value,
    include:split('automationInclude'),exclude:split('automationExclude')
  });
}
async function syncGitSources(){await automationPost('/api/automation/sync',{});}
async function registerKestraWorkflow(){
  await automationPost('/api/automation/workflows/kestra',{
    name:document.getElementById('kestraWorkflowName').value,
    namespace:document.getElementById('kestraNamespace').value,
    flow_id:document.getElementById('kestraFlowId').value
  });
}
async function loadKubernetesJobs(){
  const name=document.getElementById('jobStatusName').value.trim();
  const ns=document.getElementById('jobStatusNamespace').value.trim()||'builds';
  const url='/api/kubernetes/jobs?namespace='+encodeURIComponent(ns)+(name?'&name='+encodeURIComponent(name)+'&logs=1':'');
  const r=await fetch(url);const d=await r.json();
  document.getElementById('automationMessage').textContent=r.ok?'وضعیت Job دریافت شد.':(d.error||'خطا');
  document.getElementById('automationState').textContent=JSON.stringify(d,null,2);
}
async function deployKubernetesApp(){
  const r=await fetch('/api/kubernetes/apps',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({
    name:document.getElementById('k8sAppName').value,
    namespace:document.getElementById('k8sNamespace').value,
    image:document.getElementById('k8sImage').value,
    port:Number(document.getElementById('k8sPort').value),
    host:document.getElementById('k8sHost').value.trim()||null,
    readiness_path:document.getElementById('k8sHealthPath').value.trim()||null,
    replicas:Number(document.getElementById('k8sReplicas').value)
  })});
  const d=await r.json();
  document.getElementById('automationMessage').textContent=r.ok?'Kubernetes resource apply شد.':(d.error||'خطا');
  document.getElementById('automationState').textContent=JSON.stringify(d,null,2);
}
async function submitAndroidBuild(){
  const d=await automationPost('/api/automation/build-android',{
    source_id:document.getElementById('buildSource').value,
    commit_sha:document.getElementById('buildCommit').value.trim(),
    job_name:document.getElementById('buildJobName').value.trim(),
    namespace:document.getElementById('buildNamespace').value.trim()||'builds'
  });
  if(d.job)document.getElementById('automationMessage').textContent='Kubernetes Job: '+d.job.namespace+'/'+d.job.name;
}
loadStatus(); loadProjects(); loadArtifacts(); loadAiSettings(); loadUsers(); loadIntegrationsAndRunners(); loadAutomation();
setInterval(loadStatus, 15000);

let VIEW_MODE = localStorage.getItem("dash_view_mode") || "classic";
let AG_SESSION_ID = null;
let AG_ES = null;
let AG_STREAM_BUBBLE = null;

function setViewMode(mode) {
  VIEW_MODE = mode === "agentic" ? "agentic" : "classic";
  localStorage.setItem("dash_view_mode", VIEW_MODE);
  document.getElementById("classicView").style.display = VIEW_MODE === "classic" ? "" : "none";
  document.getElementById("agenticView").style.display = VIEW_MODE === "agentic" ? "" : "none";
  document.getElementById("btnClassicMode").classList.toggle("active", VIEW_MODE === "classic");
  document.getElementById("btnAgenticMode").classList.toggle("active", VIEW_MODE === "agentic");
  if (VIEW_MODE === "agentic") {
    loadAgentProviders();
    loadAgentSessions();
    refreshInspector();
  }
}
function useQuickPrompt(text) {
  document.getElementById("agPromptInput").value = text;
  sendAgentPrompt();
}
async function loadAgentProviders() {
  const r = await fetch("/api/agent/providers");
  if (!r.ok) return;
  const d = await r.json();
  const sel = document.getElementById("agProviderSel");
  const list = d.providers || [];
  sel.innerHTML = list.length
    ? list.map(p => `<option value="${p.id}">${p.name} (${p.provider_type}/${p.model})</option>`).join("")
    : (d.env_fallback ? `<option value="">Environment Provider (.env)</option>` : `<option value="">-- Configure AI Provider --</option>`);
  const tbl = document.getElementById("provTable");
  if (tbl) {
    tbl.innerHTML = "<tr><th>Name</th><th>Type</th><th>Model</th><th></th></tr>" +
      list.map(p => `<tr><td>${p.name}</td><td>${p.provider_type}</td><td>${p.model}</td><td><button class="danger" onclick="deleteProvider(${p.id})">✕</button></td></tr>`).join("");
  }
}
function openProviderModal() { document.getElementById("aiProviderModal").style.display = "grid"; loadAgentProviders(); }
function closeProviderModal() { document.getElementById("aiProviderModal").style.display = "none"; }
async function saveProvider() {
  const body = {
    name: document.getElementById("provName").value.trim(),
    provider_type: document.getElementById("provType").value,
    model: document.getElementById("provModel").value.trim(),
    base_url: document.getElementById("provBaseUrl").value.trim(),
    api_key: document.getElementById("provApiKey").value.trim(),
    is_default: true
  };
  const r = await fetch("/api/agent/providers", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  const d = await r.json();
  document.getElementById("provMsg").textContent = r.ok ? "Saved!" : (d.error || "Error");
  if (r.ok) { document.getElementById("provApiKey").value = ""; loadAgentProviders(); }
}
async function testDraftProvider() {
  document.getElementById("provMsg").textContent = "Testing...";
  const body = {
    provider_type: document.getElementById("provType").value,
    model: document.getElementById("provModel").value.trim(),
    base_url: document.getElementById("provBaseUrl").value.trim(),
    api_key: document.getElementById("provApiKey").value.trim()
  };
  const r = await fetch("/api/agent/providers/test", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  const d = await r.json();
  document.getElementById("provMsg").textContent = d.ok ? ("OK: " + (d.reply || "connected")) : ("Failed: " + (d.error || "error"));
}
async function deleteProvider(id) {
  await fetch("/api/agent/providers?id=" + id, { method: "DELETE" });
  loadAgentProviders();
}
async function loadAgentSessions() {
  const r = await fetch("/api/agent/sessions");
  if (!r.ok) return;
  const d = await r.json();
  const list = d.sessions || [];
  const el = document.getElementById("agSessionsList");
  el.innerHTML = list.map(s => `<div class="sess-item ${s.id === AG_SESSION_ID ? "active" : ""}" onclick="selectAgentSession('${s.id}')"><span>${s.title}</span><button class="secondary" style="padding:2px 6px" onclick="event.stopPropagation();deleteAgentSession('${s.id}')">✕</button></div>`).join("");
  if (!AG_SESSION_ID && list.length) selectAgentSession(list[0].id);
}
async function createNewAgentSession() {
  const pid = document.getElementById("agProviderSel").value;
  const r = await fetch("/api/agent/sessions", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ title: LANG === "fa" ? "نشست جدید" : "New Agent Session", provider_id: pid ? Number(pid) : null }) });
  const d = await r.json();
  if (r.ok && d.session) { AG_SESSION_ID = d.session.id; await loadAgentSessions(); selectAgentSession(d.session.id); }
}
async function deleteAgentSession(id) {
  await fetch("/api/agent/sessions/" + id, { method: "DELETE" });
  if (AG_SESSION_ID === id) { AG_SESSION_ID = null; document.getElementById("agStream").innerHTML = ""; }
  loadAgentSessions();
}
async function selectAgentSession(id) {
  AG_SESSION_ID = id;
  const r = await fetch("/api/agent/sessions/" + id);
  if (!r.ok) return;
  const d = await r.json();
  renderAgentHistory(d);
  connectAgentStream(id);
  loadAgentSessions();
}
function renderAgentHistory(d) {
  const box = document.getElementById("agStream");
  box.innerHTML = "";
  AG_STREAM_BUBBLE = null;
  const tcByMsg = {};
  for (const tc of (d.tool_calls || [])) {
    (tcByMsg[tc.message_id || 0] = tcByMsg[tc.message_id || 0] || []).push(tc);
  }
  const apprByTc = {};
  for (const ap of (d.approvals || [])) apprByTc[ap.tool_call_id] = ap;

  for (const m of (d.messages || [])) {
    if (m.role === "user") {
      box.insertAdjacentHTML("beforeend", `<div class="msg-bubble msg-user">${escapeHtml(m.content)}</div>`);
    } else if (m.role === "assistant") {
      if (m.content) box.insertAdjacentHTML("beforeend", `<div class="msg-bubble msg-assistant">${escapeHtml(m.content)}</div>`);
      for (const tc of (tcByMsg[m.id] || [])) {
        appendToolTrace(tc);
        const ap = apprByTc[tc.id];
        if (ap && ap.status === "pending") appendApprovalCard(ap);
      }
    }
  }
  box.scrollTop = box.scrollHeight;
}
function escapeHtml(s) {
  return String(s || "").replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", "\"": "&quot;" }[c]));
}
function appendToolTrace(tc) {
  const box = document.getElementById("agStream");
  const existing = document.getElementById("tc-" + tc.id);
  const html = `<details class="tool-trace" id="tc-${tc.id}"><summary>⚙ ${escapeHtml(tc.tool_name)} — ${escapeHtml(tc.status)} ${tc.duration_ms ? "(" + tc.duration_ms + "ms)" : ""}</summary><pre>${escapeHtml(JSON.stringify({ arguments: tc.arguments, result: tc.result }, null, 2))}</pre></details>`;
  if (existing) existing.outerHTML = html;
  else box.insertAdjacentHTML("beforeend", html);
  box.scrollTop = box.scrollHeight;
}
function appendApprovalCard(ap) {
  const box = document.getElementById("agStream");
  if (document.getElementById("ap-" + ap.id)) return;
  const html = `<div class="approval-card" id="ap-${ap.id}"><strong>⚠ Approval Required: <code>${escapeHtml(ap.tool_name)}</code></strong><pre>${escapeHtml(JSON.stringify(ap.arguments, null, 2))}</pre><div class="row" style="margin:6px 0 0"><button onclick="decideApproval('${ap.id}','approve')">Approve</button><button class="danger" onclick="decideApproval('${ap.id}','reject')">Reject</button></div></div>`;
  box.insertAdjacentHTML("beforeend", html);
  box.scrollTop = box.scrollHeight;
}
async function decideApproval(id, decision) {
  await fetch("/api/agent/approvals/" + id, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ decision }) });
  const el = document.getElementById("ap-" + id);
  if (el) el.innerHTML = `<strong>${decision === "approve" ? "✔ Approved" : "✖ Rejected"}</strong>`;
}
function connectAgentStream(id) {
  if (AG_ES) { AG_ES.close(); AG_ES = null; }
  AG_ES = new EventSource("/api/agent/sessions/" + id + "/stream");
  AG_ES.addEventListener("status", e => {
    const d = JSON.parse(e.data);
    document.getElementById("agStatusBadge").textContent = d.status || "idle";
    document.getElementById("agCancelBtn").style.display = (d.status === "running" || d.status === "waiting_approval") ? "" : "none";
  });
  AG_ES.addEventListener("token", e => {
    const d = JSON.parse(e.data);
    const box = document.getElementById("agStream");
    if (!AG_STREAM_BUBBLE) {
      box.insertAdjacentHTML("beforeend", `<div class="msg-bubble msg-assistant"></div>`);
      AG_STREAM_BUBBLE = box.lastElementChild;
    }
    AG_STREAM_BUBBLE.textContent += d.text || "";
    box.scrollTop = box.scrollHeight;
  });
  AG_ES.addEventListener("tool_start", e => {
    AG_STREAM_BUBBLE = null;
    const d = JSON.parse(e.data);
    appendToolTrace({ id: d.id, tool_name: d.tool_name, arguments: d.arguments, status: "running", result: {} });
  });
  AG_ES.addEventListener("tool_result", e => {
    const d = JSON.parse(e.data);
    appendToolTrace(d);
    refreshInspector();
  });
  AG_ES.addEventListener("approval_required", e => {
    appendApprovalCard(JSON.parse(e.data));
  });
  AG_ES.addEventListener("assistant_done", () => { AG_STREAM_BUBBLE = null; refreshInspector(); loadAgentSessions(); });
  AG_ES.addEventListener("error", e => {
    if (e.data) {
      const d = JSON.parse(e.data);
      document.getElementById("agStream").insertAdjacentHTML("beforeend", `<div class="msg-bubble msg-assistant err">${escapeHtml(d.error || "Agent error")}</div>`);
    }
  });
}
async function sendAgentPrompt() {
  const inp = document.getElementById("agPromptInput");
  const prompt = inp.value.trim();
  if (!prompt) return;
  if (!AG_SESSION_ID) await createNewAgentSession();
  if (!AG_SESSION_ID) return;
  inp.value = "";
  AG_STREAM_BUBBLE = null;
  document.getElementById("agStream").insertAdjacentHTML("beforeend", `<div class="msg-bubble msg-user">${escapeHtml(prompt)}</div>`);
  const pid = document.getElementById("agProviderSel").value;
  await fetch("/api/agent/sessions/" + AG_SESSION_ID + "/messages", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ prompt, provider_id: pid ? Number(pid) : null, lang: LANG })
  });
}
async function cancelAgentTurn() {
  if (AG_SESSION_ID) await fetch("/api/agent/sessions/" + AG_SESSION_ID + "/cancel", { method: "POST" });
}
async function refreshInspector() {
  const el = document.getElementById("agInspectorBody");
  if (!el) return;
  try {
    const [st, ai, appsR] = await Promise.all([fetch("/api/status").then(r => r.json()), fetch("/api/ai-settings").then(r => r.json()), fetch("/api/apps").then(r => r.json())]);
    const mem = st.system ? (st.system.memory || "-") : "-";
    const disk = st.system ? (st.system.disk_root || "-") : "-";
    const appsCount = (appsR.apps || []).length;
    const dockCount = (st.docker || []).length;
    el.innerHTML = `<div><b>Host RAM:</b> ${mem}</div><div><b>Disk /:</b> ${disk}</div><div><b>MCP Server:</b> ${badge(ai.mcp_status)}</div><div><b>n8n:</b> ${badge(ai.n8n_status)}</div><div><b>Apps:</b> ${appsCount} | <b>Docker:</b> ${dockCount}</div>`;
  } catch (e) { el.textContent = "Inspector unavailable"; }
}
setViewMode(VIEW_MODE);
</script>
</body>
</html>"""

LOGIN_HTML = """<!doctype html><html lang="fa" dir="rtl"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>ورود | Iran VPS</title><style>body{margin:0;background:#0f172a;color:#e2e8f0;font-family:Tahoma;display:grid;place-items:center;min-height:100vh}.box{width:min(360px,calc(100% - 48px));background:#1e293b;border:1px solid #334155;border-radius:14px;padding:24px}input,button{box-sizing:border-box;width:100%;padding:12px;margin:8px 0;border-radius:7px;border:1px solid #475569;background:#0f172a;color:#e2e8f0}button{background:#0284c7;border:0;cursor:pointer;font-weight:bold}#err{color:#fca5a5}</style><div class="box"><h2>ورود به داشبورد</h2><form id="login"><input name="username" autocomplete="username" placeholder="نام کاربری" required><input name="password" type="password" autocomplete="current-password" placeholder="رمز عبور" required><button>ورود امن</button></form><div id="err"></div></div><script>document.getElementById('login').addEventListener('submit',async e=>{e.preventDefault();const f=new FormData(e.target);const r=await fetch('/api/auth/login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({username:f.get('username'),password:f.get('password')})});const d=await r.json();if(r.ok)location.reload();else document.getElementById('err').textContent=d.error||'ورود ناموفق بود';});</script></html>"""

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
            mcp_status = cmd("systemctl is-active easycloud-host-mcp") or "inactive"
            n8n_status = cmd("docker inspect -f '{{.State.Status}}' ai-automation-n8n-1") or "stopped"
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
