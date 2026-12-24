"""App-Centric Workspace helpers: random subdomains and live k3s cluster inspection/control."""
from __future__ import annotations

import json
import os
import re
import secrets
import string
import subprocess

_DNS_LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_RAND_ALPHABET = string.ascii_lowercase + string.digits


def generate_random_subdomain(app_name: str, env: str = "test", base_domain: str | None = None) -> str:
    base_domain = base_domain or os.environ.get("EASYCLOUD_BASE_DOMAIN", "example.com")
    app_slug = re.sub(r"[^a-z0-9-]+", "-", str(app_name or "app").lower()).strip("-")[:24] or "app"
    env_slug = re.sub(r"[^a-z0-9-]+", "-", str(env or "test").lower()).strip("-")[:12] or "test"
    suffix = "".join(secrets.choice(_RAND_ALPHABET) for _ in range(4))
    return f"{app_slug}-{env_slug}-{suffix}.{base_domain.strip('.')}"


def _kubectl_raw(args: list[str], *, timeout: int = 15) -> tuple[int, str, str]:
    cmd = ["kubectl"]
    kubeconfig = os.environ.get("MINICLOUD_KUBECONFIG")
    if kubeconfig:
        cmd.extend(["--kubeconfig", kubeconfig])
    cmd.extend(args)
    try:
        p = subprocess.run(cmd, text=True, capture_output=True, timeout=timeout, check=False)
        return p.returncode, p.stdout, p.stderr
    except FileNotFoundError:
        return 127, "", "kubectl not installed"
    except subprocess.TimeoutExpired:
        return 124, "", "kubectl timed out"


def parse_k8s_app_status(pods_json: dict, svcs_json: dict, ing_json: dict, pvc_json: dict, top_text: str = "") -> list[dict]:
    top_map: dict[str, tuple[str, str]] = {}
    for line in (top_text or "").splitlines():
        parts = line.split()
        if len(parts) >= 3 and parts[0] != "NAME":
            top_map[parts[0]] = (parts[1], parts[2])

    ing_hosts: dict[tuple[str, str], str] = {}
    for ing in ing_json.get("items", []):
        meta = ing.get("metadata", {})
        ns = meta.get("namespace", "default")
        name = meta.get("name", "")
        rules = ing.get("spec", {}).get("rules", [])
        if rules and rules[0].get("host"):
            ing_hosts[(ns, name)] = rules[0]["host"]

    pvc_map: dict[tuple[str, str], str] = {}
    for pvc in pvc_json.get("items", []):
        meta = pvc.get("metadata", {})
        ns = meta.get("namespace", "default")
        name = meta.get("name", "")
        size = pvc.get("spec", {}).get("resources", {}).get("requests", {}).get("storage", "")
        pvc_map[(ns, name)] = size

    rows = []
    for pod in pods_json.get("items", []):
        meta = pod.get("metadata", {})
        ns = meta.get("namespace", "default")
        if ns in ("kube-system", "kube-public", "kube-node-lease"):
            continue
        pname = meta.get("name", "")
        app_label = meta.get("labels", {}).get("app") or pname.rsplit("-", 2)[0]
        status = pod.get("status", {})
        phase = status.get("phase", "Unknown")
        cstats = status.get("containerStatuses", [])
        restarts = sum(int(c.get("restartCount", 0)) for c in cstats)
        ready = all(bool(c.get("ready")) for c in cstats) if cstats else False
        cpu, mem = top_map.get(pname, ("-", "-"))
        rows.append({
            "app": app_label,
            "pod": pname,
            "namespace": ns,
            "phase": phase,
            "ready": ready,
            "restarts": restarts,
            "cpu": cpu,
            "memory": mem,
            "pvc": pvc_map.get((ns, f"{app_label}-data"), "-"),
            "domain": ing_hosts.get((ns, app_label), ""),
        })
    return rows


def get_live_k8s_services(app_filter: str = "") -> dict:
    rc, pout, perr = _kubectl_raw(["get", "pods", "-A", "-o", "json"])
    if rc != 0:
        return {"ok": False, "error": perr.strip() or "kubectl failed", "services": []}
    _, sout, _ = _kubectl_raw(["get", "svc", "-A", "-o", "json"])
    _, iout, _ = _kubectl_raw(["get", "ingress", "-A", "-o", "json"])
    _, vout, _ = _kubectl_raw(["get", "pvc", "-A", "-o", "json"])
    _, tout, _ = _kubectl_raw(["top", "pods", "-A", "--no-headers"])

    def _j(txt: str) -> dict:
        try:
            return json.loads(txt) if txt.strip() else {}
        except Exception:
            return {}

    rows = parse_k8s_app_status(_j(pout), _j(sout), _j(iout), _j(vout), tout)
    flt = str(app_filter or "").strip().lower()
    if flt:
        rows = [r for r in rows if flt in r["app"].lower() or flt in r["pod"].lower() or flt in r["namespace"].lower()]
    return {"ok": True, "services": rows}


def control_k8s_service(name: str, namespace: str, action: str, replicas: int | None = None) -> dict:
    name = str(name or "").strip().lower()
    ns = str(namespace or "default").strip().lower()
    if not _DNS_LABEL.fullmatch(name) or not _DNS_LABEL.fullmatch(ns):
        raise ValueError("Invalid Kubernetes service name or namespace")

    act = str(action or "").strip().lower()
    if act == "logs":
        rc, out, err = _kubectl_raw(["logs", "-n", ns, f"deployment/{name}", "--tail=120"])
        return {"ok": rc == 0, "output": out if rc == 0 else err}
    if act == "restart":
        rc, out, err = _kubectl_raw(["rollout", "restart", "-n", ns, f"deployment/{name}"])
        return {"ok": rc == 0, "output": out or err}
    if act == "scale":
        rep = max(0, min(int(replicas if replicas is not None else 1), 20))
        rc, out, err = _kubectl_raw(["scale", "-n", ns, f"deployment/{name}", f"--replicas={rep}"])
        return {"ok": rc == 0, "output": out or err, "replicas": rep}
    if act == "delete":
        rc, out, err = _kubectl_raw(["delete", "-n", ns, "deployment,svc,ingress,pvc", "-l", f"app={name}", "--ignore-not-found"])
        # Also delete by exact name in case labels differ
        _kubectl_raw(["delete", "-n", ns, "deployment", name, "--ignore-not-found"])
        _kubectl_raw(["delete", "-n", ns, "svc", name, "--ignore-not-found"])
        _kubectl_raw(["delete", "-n", ns, "ingress", name, "--ignore-not-found"])
        return {"ok": rc == 0, "output": out or err}
    raise ValueError(f"Unsupported action: {act}")
