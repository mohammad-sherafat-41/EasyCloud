"""Deployment target dispatchers and Git org/repo lookup for the EasyCloud wizard."""
from __future__ import annotations

import json
import urllib.request
from pathlib import Path

from . import apps, kubernetes
from .minicloud_workflows import MiniCloudWorkflowStore


def _build_k8s_manifests(app: dict) -> list[dict]:
    name = app["name"]
    rt = app["runtime_config"]
    tgt = app["target_config"]
    ns = str(tgt.get("namespace", "default")).strip() or "default"
    src = app["source_config"]
    if app["source_type"] == "docker_image":
        image = f"{src['image']}:{src.get('tag', 'latest')}" if ":" not in src["image"] else src["image"]
    else:
        image = str(src.get("image") or f"{name}:latest")

    port = int(rt.get("port", 3000))
    replicas = int(rt.get("replicas", 1))
    cpu_req = str(rt.get("cpu_request", "100m"))
    cpu_lim = str(rt.get("cpu_limit", "500m"))
    mem_req = str(rt.get("memory_request", "128Mi"))
    mem_lim = str(rt.get("memory_limit", "512Mi"))
    env_items = [{"name": k, "value": v} for k, v in (rt.get("env") or {}).items()]

    manifests = []
    if ns != "default":
        manifests.append({"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": ns}})

    # Every service gets an isolated PersistentVolumeClaim by default
    storage_size = str(tgt.get("storage_size") or "1Gi").strip()
    pvc_name = f"{name}-data"
    pvc = {
        "apiVersion": "v1",
        "kind": "PersistentVolumeClaim",
        "metadata": {"name": pvc_name, "namespace": ns},
        "spec": {
            "accessModes": ["ReadWriteOnce"],
            "storageClassName": str(tgt.get("storage_class") or "local-path"),
            "resources": {"requests": {"storage": storage_size}},
        },
    }
    manifests.append(pvc)
    mount_path = str(tgt.get("mount_path", "/data")).strip() or "/data"
    volume_mounts = [{"name": "app-data", "mountPath": mount_path}]
    volumes = [{"name": "app-data", "persistentVolumeClaim": {"claimName": pvc_name}}]

    container = {
        "name": name,
        "image": image,
        "ports": [{"containerPort": port}],
        "resources": {
            "requests": {"cpu": cpu_req, "memory": mem_req},
            "limits": {"cpu": cpu_lim, "memory": mem_lim},
        },
        "securityContext": {
            "allowPrivilegeEscalation": False,
            "seccompProfile": {"type": "RuntimeDefault"},
        },
    }
    if env_items:
        container["env"] = env_items
    container["volumeMounts"] = volume_mounts

    pod_spec = {"containers": [container], "volumes": volumes}

    manifests.append({
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {"name": name, "namespace": ns, "labels": {"app": name}},
        "spec": {
            "replicas": replicas,
            "selector": {"matchLabels": {"app": name}},
            "template": {"metadata": {"labels": {"app": name}}, "spec": pod_spec},
        },
    })
    manifests.append({
        "apiVersion": "v1",
        "kind": "Service",
        "metadata": {"name": name, "namespace": ns},
        "spec": {
            "selector": {"app": name},
            "ports": [{"port": port, "targetPort": port}],
        },
    })
    if app.get("domain"):
        manifests.append({
            "apiVersion": "networking.k8s.io/v1",
            "kind": "Ingress",
            "metadata": {"name": name, "namespace": ns},
            "spec": {
                "rules": [{
                    "host": app["domain"],
                    "http": {"paths": [{"path": "/", "pathType": "Prefix", "backend": {"service": {"name": name, "port": {"number": port}}}}]},
                }]
            },
        })
    return manifests


def _build_compose_spec(app: dict) -> dict:
    name = app["name"]
    rt = app["runtime_config"]
    src = app["source_config"]
    tgt = app["target_config"]
    port = int(rt.get("port", 3000))
    svc = {
        "ports": [f"{port}:{port}"],
        "restart": "unless-stopped",
        "cpus": float(rt.get("cpus", 0.5)),
        "mem_limit": str(rt.get("memory_limit", "512m")),
        "security_opt": ["no-new-privileges:true"],
        "volumes": [f"{name}_data:{tgt.get('mount_path', '/data')}"],
        "networks": [f"{name}_net"],
    }
    if app["source_type"] == "docker_image":
        svc["image"] = f"{src['image']}:{src.get('tag', 'latest')}" if ":" not in src["image"] else src["image"]
    else:
        sub = src.get("subfolder", ".")
        svc["build"] = {"context": "." if sub == "." else f"./{sub}"}
    if rt.get("env"):
        svc["environment"] = dict(rt["env"])
    return {
        "services": {name: svc},
        "volumes": {f"{name}_data": {}},
        "networks": {f"{name}_net": {"driver": "bridge"}},
    }


def deploy_app(app_id: str, *, dry_run: bool = True) -> dict:
    app = apps.get_app(app_id)
    if not app:
        raise ValueError("App not found")

    if app["target_type"] == "k8s":
        manifests = _build_k8s_manifests(app)
        if dry_run:
            result = {"ok": True, "dry_run": True, "target": "k8s", "manifests": manifests}
            apps.update_app_status(app["id"], "draft", result)
            return result
        ns = str(app["target_config"].get("namespace", "default")).strip() or "default"
        src = app["source_config"]
        image = f"{src['image']}:{src.get('tag', 'latest')}" if app["source_type"] == "docker_image" and ":" not in src["image"] else str(src.get("image") or f"{app['name']}:latest")
        applied = kubernetes.apply_application(
            app["name"],
            ns,
            image,
            int(app["runtime_config"]["port"]),
            replicas=int(app["runtime_config"]["replicas"]),
            host=app["domain"] or None,
            env=app["runtime_config"].get("env") or None,
            tls=app["tls_enabled"],
        )
        result = {"ok": True, "dry_run": False, "target": "k8s", "applied": applied}
        apps.update_app_status(app["id"], "running", result)
        return result

    compose_spec = _build_compose_spec(app)
    result = {
        "ok": True,
        "dry_run": dry_run,
        "target": "vm_compose",
        "deploy_path": app["target_config"].get("deploy_path"),
        "compose": compose_spec,
        "domain": app.get("domain", ""),
    }
    apps.update_app_status(app["id"], "draft" if dry_run else "running", result)
    return result


def attach_app_workflows_and_secrets(
    app: dict,
    *,
    workflow_store: MiniCloudWorkflowStore,
    templates_dir: Path | None = None,
    secrets_map: dict[str, str] | None = None,
) -> dict:
    repo = app["source_config"].get("repo") or app["name"]
    attached = []
    for wf in app.get("workflows", []):
        wf_file = wf["file"]
        if templates_dir and not (workflow_store.workflows_dir / wf_file).exists():
            tpl = Path(templates_dir) / wf_file
            if tpl.is_file():
                workflow_store.save_workflow(wf_file, tpl.read_text(encoding="utf-8"))
        cfg = workflow_store.set_repo_workflow_config(
            repo,
            wf_file,
            branch=wf.get("branch", "main"),
            folder=wf.get("folder") or app["source_config"].get("subfolder", "."),
            enabled=wf.get("auto_on_sync", True),
        )
        attached.append(cfg)

    saved_keys = []
    for k, v in (secrets_map or {}).items():
        if v:
            workflow_store.set_repo_secret(repo, k, v)
            saved_keys.append(k)

    return {"repo": repo, "attached_workflows": attached, "saved_secret_keys": saved_keys}


def list_cached_repos(cache_file: Path) -> list[str]:
    if not cache_file.exists():
        return []
    try:
        items = json.loads(cache_file.read_text(encoding="utf-8"))
    except Exception:
        return []
    repos = []
    for item in items:
        if isinstance(item, dict):
            name = item.get("repo") or item.get("nameWithOwner") or item.get("full_name")
            if name:
                repos.append(str(name).strip())
        elif isinstance(item, str) and item.strip():
            repos.append(item.strip())
    return sorted(set(repos))


def fetch_github_repos_with_fallback(token: str | None, cache_file: Path) -> dict:
    cached = list_cached_repos(cache_file)
    if not token:
        return {"source": "cache", "repos": cached}
    try:
        live_set: set[str] = set()
        page = 1
        while page <= 20:  # hard cap: 2000 repos
            req = urllib.request.Request(
                f"https://api.github.com/user/repos?per_page=100&sort=updated&page={page}",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/vnd.github+json",
                    "User-Agent": "easycloud-wizard",
                },
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            if not isinstance(data, list) or not data:
                break
            live_set.update(str(r["full_name"]) for r in data if isinstance(r, dict) and r.get("full_name"))
            if len(data) < 100:
                break
            page += 1
        live = sorted(live_set)
        if live:
            try:
                cache_file.parent.mkdir(parents=True, exist_ok=True)
                cache_file.write_text(json.dumps([{"repo": r} for r in live], ensure_ascii=False, indent=2), encoding="utf-8")
            except Exception:
                pass
        return {"source": "github_api", "repos": live or cached}
    except Exception as exc:
        return {"source": "cache_fallback", "error": str(exc), "repos": cached}
