"""Smart pre-flight checks, stack detection, repo sync, and doctor diagnostics."""

from __future__ import annotations

import secrets
import shutil
import string
from pathlib import Path
from typing import Any

from easycloud_cli.client import EasyCloudClient, EasyCloudError, redact_data


def generate_random_subdomain(
    app_name: str,
    env: str = "test",
    base_domain: str = "easycloud.local",
) -> str:
    """Generate a random subdomain in <app>-<env>-xxxx.<base_domain> format."""
    slug = "".join(c if c.isalnum() or c == "-" else "-" for c in app_name.lower()).strip("-") or "app"
    env_slug = "".join(c if c.isalnum() or c == "-" else "-" for c in env.lower()).strip("-") or "test"
    suffix = "".join(secrets.choice(string.ascii_lowercase + string.digits) for _ in range(4))
    domain_clean = base_domain.strip(".")
    return f"{slug}-{env_slug}-{suffix}.{domain_clean}"


def run_preflight(client: EasyCloudClient, workspace_path: str | None = None) -> dict[str, Any]:
    """Call /api/workspace/preflight with graceful fallback to /api/status."""
    params = {"path": workspace_path} if workspace_path else None
    try:
        res = client.get("/api/workspace/preflight", params=params)
        if isinstance(res, dict):
            return redact_data(res)
    except EasyCloudError as exc:
        if exc.status_code not in (404, 405):
            raise

    # Graceful fallback when server doesn't expose /api/workspace/preflight yet
    checks: list[dict[str, Any]] = []
    status_data: dict[str, Any] = {}
    try:
        status_data = client.get("/api/status")
        checks.append({
            "id": "server_reachable",
            "status": "ok",
            "message": "EasyCloud server is reachable",
        })
    except EasyCloudError as exc:
        checks.append({
            "id": "server_reachable",
            "status": "fail",
            "message": str(exc),
            "fix": "Start EasyCloud server or run `easycloud login --url <URL>`",
        })

    # Check GitHub token / integrations
    try:
        integ = client.get("/api/integrations")
        items = integ.get("integrations", []) if isinstance(integ, dict) else []
        has_gh = any(str(i.get("provider", "")).lower() == "github" for i in items)
        checks.append({
            "id": "github_token",
            "status": "ok" if has_gh else "warn",
            "message": "GitHub integration configured" if has_gh else "Missing GitHub token/integration",
            "fix": None if has_gh else "Add a GitHub token in EasyCloud integrations",
        })
    except EasyCloudError:
        checks.append({
            "id": "github_token",
            "status": "warn",
            "message": "Could not verify GitHub integration",
            "fix": "Ensure you are authenticated with settings permissions",
        })

    # Check k3s / Docker readiness from /api/status
    if status_data:
        k8s_ok = bool(status_data.get("k8s_ready") or status_data.get("kubernetes") or shutil.which("kubectl"))
        docker_ok = bool(status_data.get("docker") or shutil.which("docker"))
        checks.append({
            "id": "container_runtime",
            "status": "ok" if (k8s_ok or docker_ok) else "warn",
            "message": "k3s/Docker runtime detected" if (k8s_ok or docker_ok) else "Missing k3s/Docker service",
            "fix": None if (k8s_ok or docker_ok) else "Start docker or k3s service on the host",
        })

    overall_ok = all(c["status"] != "fail" for c in checks)
    return redact_data({"ok": overall_ok, "checks": checks, "fallback": True})


def detect_workspace(
    client: EasyCloudClient,
    path: str = ".",
    repo: str | None = None,
) -> dict[str, Any]:
    """Detect project stack via /api/workspace/detect with local fallback."""
    payload: dict[str, Any] = {"path": str(Path(path).resolve())}
    if repo:
        payload["repo"] = repo
    try:
        res = client.post("/api/workspace/detect", payload)
        if isinstance(res, dict):
            return redact_data(res)
    except EasyCloudError as exc:
        if exc.status_code not in (404, 405):
            raise

    # Local fallback using service_modules.stack_detect if available
    try:
        from service_modules.stack_detect import detect_stack

        detected = detect_stack(Path(path).resolve())
        return {"ok": True, "detected": detected, "fallback": True}
    except Exception:
        return {"ok": True, "detected": {"path": str(Path(path).resolve())}, "fallback": True}


def sync_workspace_repo(
    client: EasyCloudClient,
    repo: str | None = None,
    branch: str = "main",
    source_id: str | None = None,
) -> dict[str, Any]:
    """Sync repository via /api/workspace/sync-repo with fallback to /api/automation/sync."""
    payload: dict[str, Any] = {"branch": branch}
    if repo:
        payload["repo"] = repo
    if source_id:
        payload["source_id"] = source_id
    try:
        res = client.post("/api/workspace/sync-repo", payload)
        if isinstance(res, dict):
            return redact_data(res)
    except EasyCloudError as exc:
        if exc.status_code not in (404, 405):
            raise

    fallback_payload = {"source_id": source_id} if source_id else {}
    return redact_data(client.post("/api/automation/sync", fallback_payload))


def run_doctor(client: EasyCloudClient, fix: bool = False) -> dict[str, Any]:
    """Run 1-command EasyCloud diagnostics across auth, local tools, and server preflight."""
    checks: list[dict[str, Any]] = []

    # 1. Config & Auth check
    cfg_exists = client.config_path.exists()
    perms_ok = False
    if cfg_exists:
        mode = client.config_path.stat().st_mode & 0o777
        perms_ok = mode == 0o600
        if fix and not perms_ok:
            import os

            os.chmod(client.config_path, 0o600)
            perms_ok = True
    checks.append({
        "name": "config_permissions",
        "status": "ok" if (not cfg_exists or perms_ok) else "warn",
        "message": (
            "Config file permissions are 0600"
            if perms_ok
            else ("No config file yet (using auto-detect)" if not cfg_exists else "Config permissions are not 0600")
        ),
        "fix": None if (not cfg_exists or perms_ok) else f"chmod 0600 {client.config_path}",
    })

    # 2. Local CLI tools
    for tool in ("git", "docker", "kubectl"):
        found = shutil.which(tool) is not None
        checks.append({
            "name": f"tool_{tool}",
            "status": "ok" if found else "warn",
            "message": f"{tool} found in PATH" if found else f"{tool} not found in PATH",
            "fix": None if found else f"Install {tool} for local operations",
        })

    # 3. Server connectivity & preflight
    try:
        who = client.whoami()
        checks.append({
            "name": "server_auth",
            "status": "ok" if who.get("authenticated") or who.get("mode") == "local" else "warn",
            "message": f"Connected to {who.get('url')} ({who.get('mode')} mode)",
            "fix": None if who.get("authenticated") else "Run `easycloud login` to authenticate",
        })
        preflight = run_preflight(client)
        for pcheck in preflight.get("checks", []):
            checks.append({
                "name": pcheck.get("id", "preflight"),
                "status": pcheck.get("status", "ok"),
                "message": pcheck.get("message", ""),
                "fix": pcheck.get("fix"),
            })
    except EasyCloudError as exc:
        checks.append({
            "name": "server_connectivity",
            "status": "fail",
            "message": str(exc),
            "fix": "Start local EasyCloud on 127.0.0.1:8090 or run `easycloud login --url <URL>`",
        })

    healthy = all(c["status"] != "fail" for c in checks)
    return redact_data({"ok": healthy, "checks": checks})
