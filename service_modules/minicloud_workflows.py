"""Mini Cloud workflow storage kept outside Git repositories.

Workflow YAML definitions live under ``<base_dir>/workflows/`` while per-repo
bindings/configs (``config.json``) and secrets (``secrets.json``, chmod 0600)
live separately under ``<base_dir>/repo-configs/<owner__repo>/``.
"""
from __future__ import annotations

import datetime
import json
import os
import re
from pathlib import Path

SAFE_FILE = re.compile(r"^[a-zA-Z0-9._-]+$")
SAFE_SECRET_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def repo_slug(repo: str) -> str:
    raw = str(repo or "").strip().strip("/").replace("/", "__")
    slug = re.sub(r"[^a-zA-Z0-9._-]+", "-", raw).strip(".-_")
    return slug or "default"


class MiniCloudWorkflowStore:
    def __init__(self, base_dir: str | Path) -> None:
        self.base_dir = Path(base_dir)
        self.workflows_dir = self.base_dir / "workflows"
        self.repo_configs_dir = self.base_dir / "repo-configs"

    def _validate_workflow_file(self, filename: str) -> str:
        name = str(filename or "").strip()
        if not SAFE_FILE.match(name) or not (name.endswith(".yml") or name.endswith(".yaml")):
            raise ValueError("Workflow filename must end with .yml or .yaml and contain only safe characters")
        return name

    def _repo_dir(self, repo: str) -> Path:
        d = self.repo_configs_dir / repo_slug(repo)
        d.mkdir(parents=True, exist_ok=True)
        return d

    # --- Workflow definitions (stored in Mini Cloud, never in repos) ---

    def save_workflow(self, filename: str, content: str) -> Path:
        name = self._validate_workflow_file(filename)
        if not content or not str(content).strip():
            raise ValueError("Workflow content cannot be empty")
        self.workflows_dir.mkdir(parents=True, exist_ok=True)
        out = self.workflows_dir / name
        out.write_text(str(content), encoding="utf-8")
        return out

    def list_workflows(self) -> list[dict]:
        self.workflows_dir.mkdir(parents=True, exist_ok=True)
        items = []
        for f in sorted(list(self.workflows_dir.glob("*.yml")) + list(self.workflows_dir.glob("*.yaml"))):
            txt = f.read_text(encoding="utf-8", errors="replace")
            m = re.search(r"^name:\s*(.+)$", txt, re.M)
            items.append({
                "file": f.name,
                "name": m.group(1).strip().strip('"').strip("'") if m else f.name,
                "size": f.stat().st_size,
                "storage": "minicloud",
                "path": str(f),
            })
        return items

    def get_workflow(self, filename: str) -> str:
        name = self._validate_workflow_file(filename)
        f = self.workflows_dir / name
        if not f.is_file():
            raise FileNotFoundError(name)
        return f.read_text(encoding="utf-8")

    def delete_workflow(self, filename: str) -> bool:
        name = self._validate_workflow_file(filename)
        f = self.workflows_dir / name
        if f.is_file():
            f.unlink()
            return True
        return False

    # --- Per-repo workflow configs (separate from workflow definitions & secrets) ---

    def get_repo_configs(self, repo: str) -> dict:
        cf = self._repo_dir(repo) / "config.json"
        if not cf.exists():
            return {}
        return json.loads(cf.read_text(encoding="utf-8"))

    def set_repo_workflow_config(
        self,
        repo: str,
        workflow_file: str,
        *,
        branch: str = "main",
        folder: str = ".",
        path: str = "**",
        runner: str = "self-hosted",
        enabled: bool = True,
    ) -> dict:
        name = self._validate_workflow_file(workflow_file)
        if not str(repo or "").strip():
            raise ValueError("Repository identifier is required")
        cf = self._repo_dir(repo) / "config.json"
        cfg = json.loads(cf.read_text(encoding="utf-8")) if cf.exists() else {}
        entry = {
            "workflow_file": name,
            "branch": str(branch or "main").strip() or "main",
            "folder": str(folder or ".").strip() or ".",
            "path": str(path or "**").strip() or "**",
            "runner": str(runner or "self-hosted").strip() or "self-hosted",
            "enabled": bool(enabled),
            "updated_at": _now_iso(),
        }
        cfg[name] = entry
        cf.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        return entry

    def detach_repo_workflow(self, repo: str, workflow_file: str) -> bool:
        name = self._validate_workflow_file(workflow_file)
        cf = self._repo_dir(repo) / "config.json"
        if not cf.exists():
            return False
        cfg = json.loads(cf.read_text(encoding="utf-8"))
        removed = cfg.pop(name, None) is not None
        if removed:
            cf.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        return removed

    # --- Per-repo secrets (separate file, chmod 0600, values never listed) ---

    def _secrets_file(self, repo: str) -> Path:
        return self._repo_dir(repo) / "secrets.json"

    def set_repo_secret(self, repo: str, key: str, value: str) -> Path:
        k = str(key or "").strip()
        if not str(repo or "").strip() or not SAFE_SECRET_KEY.match(k) or value == "":
            raise ValueError("Valid repo, secret key, and non-empty value are required")
        sf = self._secrets_file(repo)
        data = json.loads(sf.read_text(encoding="utf-8")) if sf.exists() else {}
        data[k] = {"value": str(value), "updated_at": _now_iso()}
        sf.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.chmod(sf, 0o600)
        return sf

    def list_repo_secret_meta(self, repo: str) -> list[dict]:
        sf = self._secrets_file(repo)
        if not sf.exists():
            return []
        data = json.loads(sf.read_text(encoding="utf-8"))
        return [
            {"key": k, "set": True, "updated_at": v.get("updated_at", "") if isinstance(v, dict) else ""}
            for k, v in sorted(data.items())
        ]

    def delete_repo_secret(self, repo: str, key: str) -> bool:
        k = str(key or "").strip()
        if not SAFE_SECRET_KEY.match(k):
            raise ValueError("Invalid secret key")
        sf = self._secrets_file(repo)
        if not sf.exists():
            return False
        data = json.loads(sf.read_text(encoding="utf-8"))
        if k not in data:
            return False
        del data[k]
        sf.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.chmod(sf, 0o600)
        return True
