# Kubernetes Job execution provider

The Kubernetes adapter creates short-lived Jobs using kubectl. It does not clone repositories or retain source code. When source_snapshot_secret is supplied, a hardened init container downloads a commit-pinned tar archive, verifies SHA-256, rejects links/device entries and extracts it into the shared emptyDir workspace.

## Configuration

- Install kubectl on the Mini-Cloud control-plane host.
- Configure either in-cluster/default kubeconfig or MINICLOUD_KUBECONFIG.
- Optionally set MINICLOUD_KUBE_CONTEXT.
- Use a dedicated Kubernetes ServiceAccount/kubeconfig with only the required Job, Pod and log permissions in designated namespaces.

## Example

~~~python
from service_modules import kubernetes

job = kubernetes.create_job(
    "android-build-001",
    "builds",
    "registry.example/android-builder:jdk17-sdk35",
    ["sh", "-lc"],
    args=["./gradlew assembleRelease"],
    env={"CI": "true"},
    secret_env=[{
        "name": "SIGNING_KEY",
        "secret_name": "android-signing",
        "secret_key": "keystore",
    }],
)
~~~

The container runs as non-root, drops Linux capabilities, disables privilege escalation, uses a read-only root filesystem, disables automatic ServiceAccount token mounting, and receives a bounded emptyDir workspace. CPU, memory, ephemeral storage, active deadline and finished-Job TTL are configurable.

## Operations

- create_job: create an isolated Job.
- get_job: read Job status.
- get_job_logs: read bounded log tail.
- delete_job: request asynchronous deletion.

## Security notes

- Do not use privileged containers or mount the host Docker socket.
- Build images must be reviewed and pinned by digest in production.
- Namespace ResourceQuota, LimitRange and NetworkPolicy should be configured by the cluster administrator.
- Secret values are never accepted as plain environment values by this adapter; use secret_env references to pre-created Kubernetes Secrets.
- The provider does not create namespaces, ServiceAccounts or RBAC bindings. The explicit source-snapshot helper creates only a namespaced Secret containing a short-lived URL and checksum.
- The current implementation invokes kubectl on the Mini-Cloud control-plane host. A later deployment adapter can use the Kubernetes Python client without changing the execution-provider contract.

## Commit-pinned Android build

Use source_snapshots.create_snapshot() to export the exact commit. When shared
object storage is configured, the result includes a short-lived HTTPS download
URL and checksum. Pass that result to
kubernetes.create_android_build_job(name, namespace, image, snapshot,
object_storage_secret_name=..., source_id=...).

The source URL and checksum are placed in a namespace-scoped Kubernetes Secret
through kubectl apply stdin; they are not added to command-line arguments.
The init container checks the checksum before extracting. Configure
MINICLOUD_SNAPSHOT_INIT_IMAGE to an approved immutable image reference.

The Android builder image in build-images/android is a Gradle/JDK 17 baseline.
Build it with a verified Android command-line-tools URL and checksum, then
publish and pin the resulting image by digest. Create a Kubernetes Secret with
keys bucket, access_key, secret_key, endpoint and region for the build artifact
publisher. The endpoint and region values may be empty strings but the keys
must exist. The APK publisher uploads under build-artifacts/{source}/{commit}/.

The signed source URL is a bearer credential with a 10-minute lifetime. Do not
store it in Kestra execution history, logs or the dashboard database. For
production, create the URL just before Job submission and rotate/delete the
source Secret after the Job completes. The current helper does not yet perform
automatic Secret cleanup.

## Long-running applications

The same adapter also supports Deployment, ClusterIP Service and optional
Ingress lifecycle:

- apply_deployment() applies a rolling-update Deployment with a non-root UID,
  dropped capabilities, read-only root filesystem and optional HTTP probes.
- apply_service() exposes the selected pods inside the cluster.
- apply_ingress() creates a networking.k8s.io/v1 Ingress and can reference an
  existing TLS Secret.
- apply_application() applies the Deployment, Service and optional Ingress.
- rollout_status(), rollback_deployment() and delete_application() provide
  basic rollout/rollback/delete operations.

The dashboard exposes these operations under /api/kubernetes/apps. It does not
automatically convert arbitrary Docker Compose files into Kubernetes resources.
Keep the existing Compose deployment route for Compose projects. For stateful
services, PVCs, databases, secrets and advanced networking, use reviewed
manifests or a dedicated GitOps tool rather than relying on this first lifecycle
adapter.
