"""Kubernetes Job execution provider implemented through kubectl.

The provider creates isolated, short-lived Jobs. It never clones or stores
repositories itself; callers provide a pinned source snapshot/workspace input.
"""
import base64
import json
import os
import re
import subprocess


_DNS_LABEL = re.compile(r"^[a-z0-9](?:[-a-z0-9]*[a-z0-9])?$")
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _name(value, label):
    value = str(value or "")
    if len(value) > 63 or not _DNS_LABEL.fullmatch(value):
        raise ValueError("Invalid Kubernetes " + label)
    return value


def _kubectl(args, *, input_text=None, timeout=30):
    command = ["kubectl"]
    kubeconfig = os.environ.get("MINICLOUD_KUBECONFIG")
    context = os.environ.get("MINICLOUD_KUBE_CONTEXT")
    if kubeconfig:
        command.extend(["--kubeconfig", kubeconfig])
    if context:
        command.extend(["--context", context])
    command.extend(args)
    try:
        result = subprocess.run(
            command, input=input_text, text=True, capture_output=True,
            timeout=timeout, check=False,
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError("kubectl operation timed out") from None
    except FileNotFoundError:
        raise RuntimeError("kubectl is not installed or not on PATH") from None
    if result.returncode:
        # Do not expose command output, which may contain cluster details.
        raise RuntimeError("Kubernetes operation failed (kubectl exit " +
                           str(result.returncode) + ")")
    if result.stdout.strip():
        try:
            return json.loads(result.stdout)
        except ValueError:
            return {"output": result.stdout[-8000:]}
    return {}


def create_job(name, namespace, image, command, *, args=None, env=None,
               secret_env=None, cpu_request="500m", cpu_limit="2",
               memory_request="512Mi", memory_limit="2Gi",
               ephemeral_storage_request="2Gi", ephemeral_storage_limit="8Gi",
               timeout_seconds=3600, ttl_seconds=3600, source_snapshot_secret=None):
    name = _name(name, "Job name")
    namespace = _name(namespace, "namespace")
    if not isinstance(image, str) or not image or len(image) > 512 or image.startswith("-"):
        raise ValueError("A valid container image is required")
    if not isinstance(command, list) or not command or any(
        not isinstance(item, str) or not item or len(item) > 4096 for item in command
    ):
        raise ValueError("command must be a non-empty list of strings")
    args = args or []
    if not isinstance(args, list) or any(not isinstance(item, str) for item in args):
        raise ValueError("args must be a list of strings")
    if not isinstance(env or {}, dict) or len(env or {}) > 100:
        raise ValueError("env must be an object with at most 100 entries")
    if not isinstance(secret_env or [], list) or len(secret_env or []) > 100:
        raise ValueError("secret_env must be a list with at most 100 entries")
    env_items = [{"name": "HOME", "value": "/home/builder"},
                 {"name": "GRADLE_USER_HOME", "value": "/home/builder/.gradle"}]
    for key, value in (env or {}).items():
        if not _ENV_NAME.fullmatch(str(key)) or not isinstance(value, (str, int, float, bool)):
            raise ValueError("Invalid environment variable")
        env_items.append({"name": key, "value": str(value)})
    for item in secret_env or []:
        if not isinstance(item, dict):
            raise ValueError("Each secret_env item must be an object")
        key = item.get("name")
        secret_name = _name(item.get("secret_name"), "Secret name")
        secret_key = item.get("secret_key")
        if not isinstance(key, str) or not _ENV_NAME.fullmatch(key):
            raise ValueError("Invalid secret environment variable name")
        if not isinstance(secret_key, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,253}", secret_key):
            raise ValueError("Invalid Kubernetes Secret key")
        env_items.append({
            "name": key,
            "valueFrom": {"secretKeyRef": {"name": secret_name, "key": secret_key}},
        })
    for value, label in ((timeout_seconds, "timeout_seconds"), (ttl_seconds, "ttl_seconds")):
        if not isinstance(value, int) or value < 1 or value > 86400:
            raise ValueError(label + " must be between 1 and 86400")

    init_containers = []
    if source_snapshot_secret:
        if not isinstance(source_snapshot_secret, dict):
            raise ValueError("source_snapshot_secret must be an object")
        secret_name = _name(source_snapshot_secret.get("name"), "Secret name")
        url_key = source_snapshot_secret.get("url_key", "url")
        sha_key = source_snapshot_secret.get("sha256_key", "sha256")
        for secret_key in (url_key, sha_key):
            if not isinstance(secret_key, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,253}", secret_key):
                raise ValueError("Invalid source snapshot Secret key")
        init_containers.append({
            "name": "source-snapshot",
            "image": os.environ.get("MINICLOUD_SNAPSHOT_INIT_IMAGE", "python:3.12-alpine"),
            "command": ["python", "-c"],
            "args": [(
                "import hashlib,os,tarfile,pathlib,urllib.request; "
                "p='/tmp/source.tar'; urllib.request.urlretrieve(os.environ['SNAPSHOT_URL'],p); "
                "h=hashlib.file_digest(open(p,'rb'),'sha256').hexdigest(); "
                "assert h==os.environ['SNAPSHOT_SHA256'],'snapshot checksum mismatch'; "
                "t=tarfile.open(p,'r:*'); "
                "members=t.getmembers(); "
                "[(lambda n: (_ for _ in ()).throw(ValueError('unsafe archive path')) "
                "if n.is_absolute() or '..' in n.parts else None)(pathlib.PurePosixPath(m.name)) "
                "for m in members]; "
                "assert all(not (m.issym() or m.islnk() or m.isdev()) for m in members),"
                "'links and device files are not allowed'; "
                "t.extractall('/workspace',members=members,filter='data'); t.close(); os.remove(p)"
            )],
            "env": [
                {"name": "SNAPSHOT_URL", "valueFrom": {"secretKeyRef": {"name": secret_name, "key": url_key}}},
                {"name": "SNAPSHOT_SHA256", "valueFrom": {"secretKeyRef": {"name": secret_name, "key": sha_key}}},
            ],
            "resources": {
                "requests": {"cpu": "50m", "memory": "64Mi"},
                "limits": {"cpu": "250m", "memory": "256Mi"},
            },
            "securityContext": {
                "allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
                "capabilities": {"drop": ["ALL"]},
            },
            "volumeMounts": [
                {"name": "workspace", "mountPath": "/workspace"},
                {"name": "tmp", "mountPath": "/tmp"},
            ],
        })

    manifest = {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {
            "name": name, "namespace": namespace,
            "labels": {"app.kubernetes.io/managed-by": "mini-cloud", "mini-cloud.io/job": name},
        },
        "spec": {
            "backoffLimit": 0,
            "activeDeadlineSeconds": timeout_seconds,
            "ttlSecondsAfterFinished": ttl_seconds,
            "template": {
                "metadata": {"labels": {"mini-cloud.io/job": name}},
                "spec": {
                    "restartPolicy": "Never",
                    "automountServiceAccountToken": False,
                    "securityContext": {"runAsNonRoot": True, "runAsUser": 10001, "fsGroup": 10001,
                                        "seccompProfile": {"type": "RuntimeDefault"}},
                    "initContainers": init_containers,
                    "containers": [{
                        "name": "task", "image": image, "command": command, "args": args,
                        "env": env_items, "workingDir": "/workspace",
                        "resources": {
                            "requests": {"cpu": cpu_request, "memory": memory_request,
                                         "ephemeral-storage": ephemeral_storage_request},
                            "limits": {"cpu": cpu_limit, "memory": memory_limit,
                                       "ephemeral-storage": ephemeral_storage_limit},
                        },
                        "securityContext": {
                            "allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
                            "capabilities": {"drop": ["ALL"]},
                        },
                        "volumeMounts": [
                            {"name": "workspace", "mountPath": "/workspace"},
                            {"name": "tmp", "mountPath": "/tmp"},
                            {"name": "gradle-cache", "mountPath": "/home/builder/.gradle"},
                            {"name": "android-cache", "mountPath": "/home/builder/.android"},
                        ],
                    }],
                    "volumes": [
                        {"name": "workspace", "emptyDir": {"sizeLimit": "4Gi"}},
                        {"name": "tmp", "emptyDir": {"sizeLimit": "2Gi"}},
                        {"name": "gradle-cache", "emptyDir": {"sizeLimit": "1Gi"}},
                        {"name": "android-cache", "emptyDir": {"sizeLimit": "256Mi"}},
                    ],
                },
            },
        },
    }
    created = _kubectl(
        ["create", "-f", "-", "-o", "json", "--namespace", namespace],
        input_text=json.dumps(manifest), timeout=30,
    )
    return {
        "name": created.get("metadata", {}).get("name", name),
        "namespace": namespace,
        "uid": created.get("metadata", {}).get("uid"),
        "status": "created",
        "manifest": manifest,
    }




def _port(value, label):
    if not isinstance(value, int) or value < 1 or value > 65535:
        raise ValueError(label + " must be between 1 and 65535")
    return value


def _apply_manifest(manifest, namespace):
    return _kubectl(
        ["apply", "-f", "-", "--namespace", _name(namespace, "namespace")],
        input_text=json.dumps(manifest), timeout=45,
    )


def apply_deployment(name, namespace, image, container_port, *, replicas=1,
                     env=None, secret_env=None, cpu_request="100m",
                     cpu_limit="1", memory_request="128Mi", memory_limit="1Gi",
                     readiness_path="/health", liveness_path=None):
    name = _name(name, "Deployment name")
    namespace = _name(namespace, "namespace")
    container_port = _port(container_port, "container_port")
    if not isinstance(image, str) or not image or len(image) > 512 or image.startswith("-"):
        raise ValueError("A valid container image is required")
    if not isinstance(replicas, int) or replicas < 1 or replicas > 20:
        raise ValueError("replicas must be between 1 and 20")
    env_items = []
    for key, value in (env or {}).items():
        if not _ENV_NAME.fullmatch(str(key)) or not isinstance(value, (str, int, float, bool)):
            raise ValueError("Invalid environment variable")
        env_items.append({"name": key, "value": str(value)})
    for item in secret_env or []:
        if not isinstance(item, dict):
            raise ValueError("Each secret_env item must be an object")
        key = item.get("name")
        secret_name = _name(item.get("secret_name"), "Secret name")
        secret_key = item.get("secret_key")
        if not isinstance(key, str) or not _ENV_NAME.fullmatch(key):
            raise ValueError("Invalid secret environment variable name")
        if not isinstance(secret_key, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,253}", secret_key):
            raise ValueError("Invalid Kubernetes Secret key")
        env_items.append({"name": key, "valueFrom": {
            "secretKeyRef": {"name": secret_name, "key": secret_key}
        }})
    labels = {"app.kubernetes.io/managed-by": "mini-cloud",
              "app.kubernetes.io/name": name}
    container = {
        "name": name, "image": image, "ports": [{"name": "http", "containerPort": container_port}],
        "env": env_items,
        "resources": {
            "requests": {"cpu": cpu_request, "memory": memory_request},
            "limits": {"cpu": cpu_limit, "memory": memory_limit},
        },
        "securityContext": {
            "allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
            "capabilities": {"drop": ["ALL"]},
        },
        "volumeMounts": [{"name": "tmp", "mountPath": "/tmp"}],
    }
    for key, path in (("readinessProbe", readiness_path), ("livenessProbe", liveness_path)):
        if path:
            if not isinstance(path, str) or not path.startswith("/") or len(path) > 256:
                raise ValueError("Probe paths must be relative HTTP paths")
            container[key] = {"httpGet": {"path": path, "port": "http"},
                              "initialDelaySeconds": 10, "periodSeconds": 10}
    manifest = {
        "apiVersion": "apps/v1", "kind": "Deployment",
        "metadata": {"name": name, "namespace": namespace, "labels": labels},
        "spec": {
            "replicas": replicas,
            "strategy": {"type": "RollingUpdate",
                         "rollingUpdate": {"maxSurge": 1, "maxUnavailable": 0}},
            "selector": {"matchLabels": {"app.kubernetes.io/name": name}},
            "template": {
                "metadata": {"labels": labels},
                "spec": {
                    "automountServiceAccountToken": False,
                    "securityContext": {"runAsNonRoot": True, "runAsUser": 10001,
                                        "seccompProfile": {"type": "RuntimeDefault"}},
                    "containers": [container],
                    "volumes": [{"name": "tmp", "emptyDir": {"sizeLimit": "256Mi"}}],
                },
            },
        },
    }
    return _apply_manifest(manifest, namespace)


def apply_service(name, namespace, port, target_port=None):
    name = _name(name, "Service name")
    namespace = _name(namespace, "namespace")
    port = _port(port, "service port")
    target_port = _port(target_port if target_port is not None else port, "target port")
    manifest = {
        "apiVersion": "v1", "kind": "Service",
        "metadata": {"name": name, "namespace": namespace,
                     "labels": {"app.kubernetes.io/managed-by": "mini-cloud"}},
        "spec": {
            "type": "ClusterIP",
            "selector": {"app.kubernetes.io/name": name},
            "ports": [{"name": "http", "port": port, "targetPort": target_port,
                       "protocol": "TCP"}],
        },
    }
    return _apply_manifest(manifest, namespace)


def apply_ingress(name, namespace, host, service_name, service_port, *,
                  ingress_class=None, tls_secret=None, path="/"):
    name = _name(name, "Ingress name")
    namespace = _name(namespace, "namespace")
    service_name = _name(service_name, "Service name")
    service_port = _port(service_port, "service port")
    if not isinstance(host, str) or len(host) > 253 or not re.fullmatch(
        r"(?=.{1,253}$)(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?)(?:\.(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?))*",
        host,
    ):
        raise ValueError("Invalid Ingress host")
    if not isinstance(path, str) or not path.startswith("/") or len(path) > 256:
        raise ValueError("Ingress path must start with /")
    spec = {"rules": [{
        "host": host,
        "http": {"paths": [{
            "path": path, "pathType": "Prefix",
            "backend": {"service": {"name": service_name,
                                    "port": {"number": service_port}}},
        }]},
    }]}
    if ingress_class:
        spec["ingressClassName"] = _name(ingress_class, "Ingress class")
    if tls_secret:
        spec["tls"] = [{"hosts": [host], "secretName": _name(tls_secret, "TLS Secret name")}]
    manifest = {
        "apiVersion": "networking.k8s.io/v1", "kind": "Ingress",
        "metadata": {"name": name, "namespace": namespace,
                     "labels": {"app.kubernetes.io/managed-by": "mini-cloud"}},
        "spec": spec,
    }
    return _apply_manifest(manifest, namespace)


def apply_application(name, namespace, image, port, *, replicas=1, host=None,
                      service_port=None, ingress_class=None, tls_secret=None,
                      env=None, secret_env=None, readiness_path="/health",
                      liveness_path=None):
    deployment = apply_deployment(
        name, namespace, image, port, replicas=replicas, env=env,
        secret_env=secret_env, readiness_path=readiness_path,
        liveness_path=liveness_path,
    )
    service = apply_service(name, namespace, service_port or port, port)
    ingress = None
    if host:
        ingress = apply_ingress(
            name, namespace, host, name, service_port or port,
            ingress_class=ingress_class, tls_secret=tls_secret,
        )
    return {"name": name, "namespace": namespace, "deployment": deployment,
            "service": service, "ingress": ingress, "status": "applied"}


def rollout_status(name, namespace, timeout_seconds=300):
    name = _name(name, "Deployment name")
    namespace = _name(namespace, "namespace")
    if not isinstance(timeout_seconds, int) or timeout_seconds < 1 or timeout_seconds > 3600:
        raise ValueError("timeout_seconds must be between 1 and 3600")
    return _kubectl(
        ["rollout", "status", "deployment/" + name, "-n", namespace,
         "--timeout=" + str(timeout_seconds) + "s"],
        timeout=timeout_seconds + 15,
    )


def rollback_deployment(name, namespace):
    name = _name(name, "Deployment name")
    namespace = _name(namespace, "namespace")
    return _kubectl(["rollout", "undo", "deployment/" + name, "-n", namespace])


def delete_application(name, namespace):
    name = _name(name, "Application name")
    namespace = _name(namespace, "namespace")
    results = {}
    for kind in ("ingress", "service", "deployment"):
        results[kind] = _kubectl(
            ["delete", kind, name, "-n", namespace, "--ignore-not-found=true",
             "--wait=false", "-o", "json"]
        )
    return results


def create_source_snapshot_secret(name, namespace, download_url, sha256):
    """Create/update a namespace-scoped Secret without putting values in argv."""
    name = _name(name, "Secret name")
    namespace = _name(namespace, "namespace")
    if not isinstance(download_url, str) or not download_url.startswith("https://") or len(download_url) > 8192:
        raise ValueError("A valid HTTPS source snapshot URL is required")
    if not isinstance(sha256, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", sha256):
        raise ValueError("A SHA-256 checksum is required")
    manifest = {
        "apiVersion": "v1", "kind": "Secret",
        "metadata": {"name": name, "namespace": namespace,
                     "labels": {"app.kubernetes.io/managed-by": "mini-cloud"}},
        "type": "Opaque",
        "data": {
            "url": base64.b64encode(download_url.encode("utf-8")).decode("ascii"),
            "sha256": base64.b64encode(sha256.encode("ascii")).decode("ascii"),
        },
    }
    return _kubectl(["apply", "-f", "-"], input_text=json.dumps(manifest), timeout=30)


def create_android_build_job(name, namespace, image, snapshot, *,
                             object_storage_secret_name, source_id,
                             cpu_request="1", cpu_limit="4",
                             memory_request="2Gi", memory_limit="6Gi",
                             timeout_seconds=7200, ttl_seconds=86400):
    """Create a snapshot Secret and an isolated Android build Job.

    object_storage_secret_name must reference an existing Kubernetes Secret
    with bucket, access_key and secret_key keys; endpoint and region are optional.
    """
    name = _name(name, "Job name")
    namespace = _name(namespace, "namespace")
    storage_secret = _name(object_storage_secret_name, "Secret name")
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get("shared_object"), dict):
        raise ValueError("A shared-object source snapshot is required")
    shared = snapshot["shared_object"]
    url = shared.get("download_url")
    checksum = snapshot.get("sha256")
    commit = snapshot.get("commit_sha")
    if not isinstance(commit, str) or not re.fullmatch(r"[a-fA-F0-9]{40,64}", commit):
        raise ValueError("A full source commit SHA is required")
    secret_name = _name(name[:55] + "-source", "Secret name")
    create_source_snapshot_secret(secret_name, namespace, url, checksum)
    secret_env = [
        {"name": "MINICLOUD_OBJECT_STORE_BUCKET", "secret_name": storage_secret, "secret_key": "bucket"},
        {"name": "MINICLOUD_OBJECT_STORE_ACCESS_KEY", "secret_name": storage_secret, "secret_key": "access_key"},
        {"name": "MINICLOUD_OBJECT_STORE_SECRET_KEY", "secret_name": storage_secret, "secret_key": "secret_key"},
        {"name": "MINICLOUD_OBJECT_STORE_ENDPOINT", "secret_name": storage_secret, "secret_key": "endpoint"},
        {"name": "MINICLOUD_OBJECT_STORE_REGION", "secret_name": storage_secret, "secret_key": "region"},
    ]
    return create_job(
        name, namespace, image, ["/usr/local/bin/build-apk"],
        env={"MINICLOUD_SOURCE_ID": str(source_id), "MINICLOUD_COMMIT_SHA": commit},
        secret_env=secret_env, cpu_request=cpu_request, cpu_limit=cpu_limit,
        memory_request=memory_request, memory_limit=memory_limit,
        timeout_seconds=timeout_seconds, ttl_seconds=ttl_seconds,
        source_snapshot_secret={"name": secret_name},
    )


def list_jobs(namespace, limit=100):
    namespace = _name(namespace, "namespace")
    if not isinstance(limit, int) or limit < 1 or limit > 500:
        raise ValueError("limit must be between 1 and 500")
    result = _kubectl([
        "get", "jobs", "-n", namespace,
        "-l", "app.kubernetes.io/managed-by=mini-cloud",
        "--sort-by=.metadata.creationTimestamp", "-o", "json",
    ])
    items = result.get("items", [])
    return items[-limit:] if isinstance(items, list) else []

def get_job(name, namespace):
    name = _name(name, "Job name")
    namespace = _name(namespace, "namespace")
    return _kubectl(["get", "job", name, "-n", namespace, "-o", "json"])


def get_job_logs(name, namespace, tail_lines=500):
    name = _name(name, "Job name")
    namespace = _name(namespace, "namespace")
    if not isinstance(tail_lines, int) or tail_lines < 1 or tail_lines > 10000:
        raise ValueError("tail_lines must be between 1 and 10000")
    result = _kubectl(
        ["logs", "job/" + name, "-n", namespace, "--all-containers=true",
         "--tail=" + str(tail_lines)],
        timeout=30,
    )
    return result.get("output", "")


def delete_job(name, namespace):
    name = _name(name, "Job name")
    namespace = _name(namespace, "namespace")
    return _kubectl(["delete", "job", name, "-n", namespace, "--wait=false", "-o", "json"])
