"""Normalized Application model and SQLite persistence for the EasyCloud deploy wizard."""
from __future__ import annotations

import json
import re
import uuid

from .store import connect

VALID_SOURCE_TYPES = ("git", "docker_image", "helm", "manifest", "compose")
VALID_TARGET_TYPES = ("k8s", "vm_compose")
VALID_STATUSES = ("draft", "deploying", "running", "failed", "stopped")

_DNS_LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_DOMAIN_RE = re.compile(r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
_SECRET_KEY_HINT = re.compile(r"(password|secret|token|private_key|api_key)", re.I)


def initialize() -> None:
    with connect() as db:
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS apps (
              id TEXT PRIMARY KEY,
              tenant_id INTEGER NOT NULL DEFAULT 1,
              name TEXT NOT NULL UNIQUE,
              display_name TEXT NOT NULL DEFAULT '',
              source_type TEXT NOT NULL CHECK(source_type IN ('git','docker_image','helm','manifest','compose')),
              source_config_json TEXT NOT NULL DEFAULT '{}',
              domain TEXT NOT NULL DEFAULT '',
              tls_enabled INTEGER NOT NULL DEFAULT 1,
              runtime_config_json TEXT NOT NULL DEFAULT '{}',
              target_type TEXT NOT NULL CHECK(target_type IN ('k8s','vm_compose')),
              target_config_json TEXT NOT NULL DEFAULT '{}',
              workflows_json TEXT NOT NULL DEFAULT '[]',
              status TEXT NOT NULL DEFAULT 'draft',
              last_deploy_json TEXT NOT NULL DEFAULT '{}',
              created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
              updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_apps_tenant ON apps(tenant_id);
            """
        )


def validate_app_name(name: str) -> str:
    val = str(name or "").strip().lower()
    if not _DNS_LABEL.fullmatch(val):
        raise ValueError("App name must be a valid DNS label (lowercase alphanumeric and hyphens, 1-63 chars)")
    return val


def validate_subfolder(subfolder: str | None) -> str:
    raw = str(subfolder if subfolder is not None else ".").strip()
    if not raw or raw in ("/", "."):
        return "."
    cleaned = raw.strip("/")
    if not cleaned or cleaned == ".":
        return "."
    parts = cleaned.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise ValueError("Subfolder must be a safe relative path without '..'")
    return cleaned


def validate_domain(domain: str | None) -> str:
    val = str(domain or "").strip().lower()
    if not val:
        return ""
    if not _DOMAIN_RE.fullmatch(val):
        raise ValueError("Invalid custom domain name")
    return val


def _validate_source(source_type: str, cfg: dict) -> dict:
    if source_type not in VALID_SOURCE_TYPES:
        raise ValueError(f"Unsupported source_type: {source_type}")
    if not isinstance(cfg, dict):
        raise ValueError("source_config must be an object")
    out = dict(cfg)
    if source_type == "git":
        repo = str(out.get("repo", "")).strip()
        if not repo or "/" not in repo or ".." in repo:
            raise ValueError("Git source requires a valid 'owner/repo'")
        out["repo"] = repo
        out["org"] = str(out.get("org", repo.split("/", 1)[0])).strip()
        out["ref"] = str(out.get("ref", "main")).strip() or "main"
        out["subfolder"] = validate_subfolder(out.get("subfolder", "."))
    elif source_type == "docker_image":
        image = str(out.get("image", "")).strip()
        if not image or image.startswith("-") or len(image) > 512:
            raise ValueError("docker_image source requires a valid container image")
        out["image"] = image
        out["tag"] = str(out.get("tag", "latest")).strip() or "latest"
    elif source_type == "helm":
        chart = str(out.get("chart", "")).strip()
        if not chart:
            raise ValueError("helm source requires 'chart'")
        out["chart"] = chart
        out["chart_version"] = str(out.get("chart_version", "")).strip()
    elif source_type in ("manifest", "compose"):
        content = str(out.get("content", "") or out.get("url", "")).strip()
        if not content:
            raise ValueError(f"{source_type} source requires 'content' or 'url'")
    return out


def _validate_runtime(cfg: dict | None) -> dict:
    cfg = dict(cfg or {})
    port = int(cfg.get("port", 3000))
    replicas = int(cfg.get("replicas", 1))
    if port < 1 or port > 65535:
        raise ValueError("port must be between 1 and 65535")
    if replicas < 1 or replicas > 50:
        raise ValueError("replicas must be between 1 and 50")
    env = cfg.get("env", {}) or {}
    if not isinstance(env, dict):
        raise ValueError("runtime_config.env must be a key-value object")
    for k in env:
        if _SECRET_KEY_HINT.search(str(k)):
            raise ValueError(f"Secret-like env var '{k}' must be stored via repo secrets, not runtime_config.env")
    return {"port": port, "replicas": replicas, "env": {str(k): str(v) for k, v in env.items()}}


def _validate_workflows(workflows: list | None) -> list[dict]:
    items = workflows or []
    if not isinstance(items, list):
        raise ValueError("workflows must be a list")
    out = []
    for item in items:
        if isinstance(item, str):
            out.append({"file": item.strip(), "branch": "main", "folder": ".", "auto_on_sync": True})
        elif isinstance(item, dict) and item.get("file"):
            out.append({
                "file": str(item["file"]).strip(),
                "branch": str(item.get("branch", "main")).strip() or "main",
                "folder": validate_subfolder(item.get("folder", ".")),
                "auto_on_sync": bool(item.get("auto_on_sync", True)),
            })
        else:
            raise ValueError("Each workflow entry must be a filename or object with 'file'")
    return out


def _row_to_dict(row) -> dict | None:
    if not row:
        return None
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "name": row["name"],
        "display_name": row["display_name"],
        "source_type": row["source_type"],
        "source_config": json.loads(row["source_config_json"]),
        "domain": row["domain"],
        "tls_enabled": bool(row["tls_enabled"]),
        "runtime_config": json.loads(row["runtime_config_json"]),
        "target_type": row["target_type"],
        "target_config": json.loads(row["target_config_json"]),
        "workflows": json.loads(row["workflows_json"]),
        "status": row["status"],
        "last_deploy": json.loads(row["last_deploy_json"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def create_app(
    *,
    name: str,
    source_type: str,
    source_config: dict,
    target_type: str,
    target_config: dict | None = None,
    tenant_id: int = 1,
    display_name: str = "",
    domain: str = "",
    tls_enabled: bool = True,
    runtime_config: dict | None = None,
    workflows: list | None = None,
) -> dict:
    initialize()
    app_name = validate_app_name(name)
    src_cfg = _validate_source(source_type, source_config)
    if target_type not in VALID_TARGET_TYPES:
        raise ValueError(f"Unsupported target_type: {target_type}")
    dom = validate_domain(domain)
    rt_cfg = _validate_runtime(runtime_config)
    wf_list = _validate_workflows(workflows)
    tgt_cfg = dict(target_config or {})
    if target_type == "k8s":
        tgt_cfg.setdefault("namespace", "default")
    else:
        tgt_cfg.setdefault("deploy_path", f"/opt/projects/{app_name}")

    app_id = uuid.uuid4().hex[:12]
    with connect() as db:
        db.execute(
            """
            INSERT INTO apps(
              id, tenant_id, name, display_name, source_type, source_config_json,
              domain, tls_enabled, runtime_config_json, target_type, target_config_json,
              workflows_json, status
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'draft')
            """,
            (
                app_id,
                int(tenant_id or 1),
                app_name,
                str(display_name or app_name).strip(),
                source_type,
                json.dumps(src_cfg, ensure_ascii=False),
                dom,
                1 if tls_enabled else 0,
                json.dumps(rt_cfg, ensure_ascii=False),
                target_type,
                json.dumps(tgt_cfg, ensure_ascii=False),
                json.dumps(wf_list, ensure_ascii=False),
            ),
        )
    return get_app(app_id)


def get_app(app_id: str) -> dict | None:
    initialize()
    with connect() as db:
        row = db.execute("SELECT * FROM apps WHERE id=? OR name=?", (app_id, app_id)).fetchone()
    return _row_to_dict(row)


def list_apps(tenant_id: int | None = None, target_type: str | None = None) -> list[dict]:
    initialize()
    clauses, params = [], []
    if tenant_id is not None:
        clauses.append("tenant_id=?")
        params.append(int(tenant_id))
    if target_type:
        clauses.append("target_type=?")
        params.append(str(target_type))
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    with connect() as db:
        rows = db.execute(f"SELECT * FROM apps {where} ORDER BY created_at DESC, id DESC", params).fetchall()
    return [_row_to_dict(r) for r in rows]


def update_app_status(app_id: str, status: str, last_deploy: dict | None = None) -> dict | None:
    if status not in VALID_STATUSES:
        raise ValueError(f"Invalid status: {status}")
    with connect() as db:
        db.execute(
            "UPDATE apps SET status=?, last_deploy_json=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (status, json.dumps(last_deploy or {}, ensure_ascii=False), app_id),
        )
    return get_app(app_id)


def delete_app(app_id: str) -> bool:
    initialize()
    with connect() as db:
        cur = db.execute("DELETE FROM apps WHERE id=? OR name=?", (app_id, app_id))
    return cur.rowcount > 0
