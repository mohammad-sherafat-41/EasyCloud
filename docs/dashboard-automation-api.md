# Dashboard automation and Kubernetes API

All dashboard endpoints below require an authenticated session unless noted.
Repository automation and artifact listing require the projects:write permission;
Kubernetes deployment operations require deploy permission.

## Repository automation

- GET /api/automation/sources — list registered Git sources.
- POST /api/automation/sources — register {name, clone_url, ref}.
- GET /api/automation/workflows — list local and Kestra workflows.
- POST /api/automation/workflows/kestra — register {name, namespace, flow_id}.
- GET /api/automation/rules — list repository/folder rules.
- POST /api/automation/rules — create {source_id, name, workflow_id, include, exclude}.
- POST /api/automation/sync — poll all sources; optionally pass source_id for one source.
- GET /api/automation/runs — recent rule dispatch history.
- POST /api/automation/build-android — create a commit-pinned source snapshot and submit an Android Job.
- GET /api/automation/build-artifacts — list recent shared APK objects with short-lived download URLs.

The dashboard build action does not send the signed source URL to the browser. The
control plane creates it immediately before the Kubernetes Job and places it in
a namespace-scoped Secret.

## Kubernetes application lifecycle

- GET /api/kubernetes/jobs?namespace=builds — list Mini-Cloud Jobs; add name=...&logs=1 to fetch one Job and its log tail.
- POST /api/kubernetes/apps — apply Deployment and ClusterIP Service; optionally add Ingress.
- POST /api/kubernetes/apps/rollout — wait for a Deployment rollout.
- POST /api/kubernetes/apps/rollback — undo the latest Deployment rollout.
- POST /api/kubernetes/apps/delete — delete the named Ingress, Service and Deployment.

These routes preserve the existing Docker Compose service path. They do not
translate arbitrary Compose files into Kubernetes manifests.

## Kestra build callback

POST /api/build-jobs is intended for Kestra, not browser sessions. It requires:

    Authorization: Bearer <MINICLOUD_JOB_API_TOKEN>

The API accepts source_id and commit_sha, fetches and verifies the exact commit,
creates the temporary signed source URL and Kubernetes Secret, then submits the
Job. The URL itself is not a Kestra input or execution-history field.

Configure Kestra secrets:
- MINICLOUD_JOB_API_URL — base URL of the dashboard control plane.
- MINICLOUD_JOB_API_TOKEN — same value as the control plane token.

## Required control-plane environment

- MINICLOUD_JOB_API_TOKEN — long random bearer token for Kestra callback.
- MINICLOUD_ANDROID_BUILDER_IMAGE — published Android builder image, pinned by digest.
- MINICLOUD_BUILD_OBJECT_STORE_SECRET — existing Kubernetes Secret name.
- MINICLOUD_BUILD_NAMESPACE — default build namespace (default: builds).
- MINICLOUD_SNAPSHOT_INIT_IMAGE — approved immutable Python init image reference.
- MINICLOUD_KUBECONFIG / MINICLOUD_KUBE_CONTEXT — optional kubectl selection.
- MINICLOUD_OBJECT_STORE_BUCKET — enables shared object storage.
- MINICLOUD_OBJECT_STORE_ENDPOINT — optional S3-compatible endpoint.
- MINICLOUD_OBJECT_STORE_REGION — object storage region.
- MINICLOUD_OBJECT_STORE_ACCESS_KEY / MINICLOUD_OBJECT_STORE_SECRET_KEY — optional credentials.

The Kubernetes object-store Secret must contain keys bucket, access_key,
secret_key, endpoint and region. Use empty values for endpoint/region when not
needed. Limit its read access to the build namespace and rotate credentials.

## Important boundaries

- Use HTTPS for the object-store endpoint because the snapshot URL is a bearer credential.
- The API host still keeps local SQLite artifact metadata; this is not multi-replica HA.
- Build output uploads directly to S3-compatible storage; the dashboard lists
  the resulting object keys and creates 5-minute download URLs on demand.
- Configure the systemd poll timer on one host only until shared lease election exists.
- No endpoint in this change performs a live deployment or creates cluster resources
  until an authenticated user or Kestra flow explicitly invokes it.
