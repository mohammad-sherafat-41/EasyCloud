# Mini-Cloud Automation Platform — Implementation Report

**Date:** 2026-12-22  
**Repository:** mohammad-sherafat-41/mini-cloud  
**Implementation branch:** feature/passive-git-kubernetes-automation  
**Pull request:** https://github.com/mohammad-sherafat-41/mini-cloud/pull/23  
**Parent epic:** #15

## 1. Executive summary

This implementation extends the existing Mini-Cloud service-module foundation toward a passive Git automation and Kubernetes execution control plane.

The core architectural decision is preserved: GitHub remains the source of truth; Kubernetes is an execution and service runtime, not a persistent Git repository host. Git changes are detected through Git transport rather than GitHub REST API polling or mandatory webhooks. Workflow orchestration is delegated to Kestra, while Mini-Cloud retains its dashboard, authorization, project and service concepts.

The branch contains implementation foundations for passive Git synchronization, repository/folder automation rules, Kestra-backed WorkflowAsService, Kubernetes Job execution and artifact storage.

**This is not yet a production-ready end-to-end APK pipeline.** Dashboard UI/API wiring, source snapshot handoff into Kubernetes, shared object storage, builder images, live infrastructure validation and long-running Kubernetes service management remain outstanding.

## 2. Existing repository findings

The existing repository already contained:
- Python dashboard with SQLite-backed authentication, role-based access and audit events.
- GitHub/GitLab integration records and encrypted provider credentials.
- ActionAsService and FunctionAsService foundations.
- Sequential WorkflowAsService and workflow run history.
- DbAsService adapters and MCP tool projection.
- n8n deployment and MCP integration.
- Existing Docker Compose project/service deployment path.

The implementation reuses these modules and preserves Docker Compose compatibility. It does not replace the dashboard or introduce a required Git hosting server.

## 3. Implemented foundations

### 3.1 Passive Git source connector

File: service_modules/git_sources.py

Capabilities:
- Register a repository using a Git clone URL and branch/ref.
- Synchronize using Git CLI operations; no GitHub REST API or webhook dependency.
- Use a temporary bare repository per sync and remove it automatically.
- Persist source metadata, last observed commit SHA and deduplicated source events only.
- Detect changed paths between observed commits.
- Detect force-push/shallow-history cases and flag a required full rule rescan.
- Support runtime-only HTTP(S)/ALL proxy variables and SSH agent environment.
- Reject embedded URL credentials and unsafe refs.
- Expose include/exclude glob matching helpers.

Initial sync establishes a baseline and does not trigger a folder-change build.

### 3.2 Repository and folder automation service

File: service_modules/automation.py

Capabilities:
- Bind a Git source to an existing Mini-Cloud workflow.
- Configure include/exclude path patterns.
- Enable/disable and list automation rules.
- Process source events and dispatch matching workflows.
- Avoid duplicate dispatch for the same rule/event.
- Skip initial baseline syncs.
- Trigger full-rescan rules after a history rewrite.
- Provide poll_all_sources() as a scheduler tick that can be called from a managed systemd timer or Kestra schedule.

The service layer is present; the dashboard UI, RBAC-protected HTTP routes and managed scheduler are not yet connected.

### 3.3 Kestra adapter and WorkflowAsService facade

Files:
- service_modules/kestra.py
- service_modules/workflows.py

Capabilities:
- Kestra OSS REST client.
- Basic Auth or Bearer token configuration via environment variables.
- Flow YAML creation.
- Flow execution with multipart scalar inputs.
- Execution lookup, listing and cancellation.
- Register a Kestra flow as a Mini-Cloud workflow.
- Trigger and persist external execution references.
- Refresh normalized status and request cancellation.
- Preserve the existing local sequential workflow execution path.

Kestra server deployment, dashboard controls and live-instance smoke tests are still required.

### 3.4 Kubernetes Job execution provider

File: service_modules/kubernetes.py

Capabilities:
- Create, inspect, read logs from and delete Kubernetes Jobs through kubectl.
- Use bounded CPU, memory and ephemeral storage.
- Apply active deadlines and TTL cleanup.
- Run non-root with privilege escalation disabled, capabilities dropped, read-only root filesystem and RuntimeDefault seccomp.
- Disable automatic ServiceAccount token mounting.
- Reference pre-created Kubernetes Secrets instead of passing signing secrets as plain values.
- Provide ephemeral workspace, tmp, Gradle and Android cache volumes.

The provider does not clone source code. It expects a future workflow/source staging layer to provide a pinned workspace or an artifact reference.

### 3.5 Artifact storage foundation

File: service_modules/artifacts.py

Capabilities:
- Local filesystem artifact backend.
- SQLite metadata.
- Atomic writes and streamed file ingestion.
- SHA-256 checksum metadata.
- Opaque artifact IDs and sanitized display filenames.
- Owner-scoped reads/deletes.
- Listing and metadata lookup.

The initial backend is single-host local storage. Multi-node execution needs an S3-compatible shared backend and retention/quota workers.

## 4. Added tests

New test files:
- tests/test_git_sources.py
- tests/test_repository_automation.py
- tests/test_kestra_adapter.py
- tests/test_kestra_workflows.py
- tests/test_kubernetes_jobs.py
- tests/test_artifacts.py

Existing MCP projection test was made independent of action ordering.

Test command:

~~~bash
python -m unittest discover -s tests -v
~~~

### CI status

The repository's existing GitHub Actions workflow targets the labels self-hosted, linux, x64. GitHub Actions runs were created for the pull request but remained queued with runner_id=null when this report was prepared. Consequently, the test suite has **not** been confirmed passing by CI.

Latest observed run:
https://github.com/mohammad-sherafat-41/mini-cloud/actions/runs/50953055018

No live test has been performed against GitHub Git transport from iran-vps or against a Kubernetes cluster.

## 5. Pull request and issue tracking

Pull request:
https://github.com/mohammad-sherafat-41/mini-cloud/pull/23

Epic:
https://github.com/mohammad-sherafat-41/mini-cloud/issues/15

Implementation issue references:
- #16 Kestra integration
- #17 Passive Git connector
- #18 Kubernetes Job execution
- #19 Repository/folder automation
- #20 Android APK/AAB build templates
- #21 Kubernetes service runtime
- #22 Artifact storage and observability

Progress comments were added to the epic and all seven implementation issues.

## 6. Important remaining work

### Priority 0 — validate execution prerequisites
1. Restore/verify the IranVPS self-hosted GitHub Actions runner connection; current CI jobs have no assigned runner.
2. Run the full unit test suite and fix any failures.
3. Test DNS, TLS, Git advertisement and Git object transfer separately from iran-vps, using HTTPS/SSH and configured proxy where required.
4. Validate kubectl connectivity with a least-privilege ServiceAccount and a dedicated build namespace.

### Priority 1 — complete the first vertical slice
1. Add commit-pinned source snapshot export from the passive Git connector.
2. Transfer the snapshot securely to the Kubernetes execution workspace (prefer a shared S3-compatible artifact store and short-lived scoped access).
3. Add a reviewed Android/Flutter builder image with pinned JDK/Android SDK/Gradle versions.
4. Connect folder-rule dispatch to Kestra and Kubernetes execution.
5. Publish APK/AAB artifacts with commit, workflow, toolchain and checksum metadata.
6. Add dashboard pages/APIs for repository sources, folder rules, executions, logs and downloads.
7. Run a real acceptance test: folder change → passive sync → Kestra flow → Kubernetes Job → APK artifact.

### Priority 2 — production readiness
1. Add S3-compatible storage backend (MinIO or another S3-compatible service).
2. Add artifact retention, quotas, authenticated downloads and cleanup.
3. Add leader/lease protection for the polling scheduler in multi-replica deployments.
4. Add secret management, network policies, namespace quotas and image digest pinning.
5. Add unified trace correlation across Git event, workflow execution, Kubernetes Job, artifact and deployment.
6. Add long-running Kubernetes Deployment/Service/Ingress lifecycle, rollout, rollback and health status while retaining Docker Compose support.
7. Add a Headlamp link/integration for detailed Kubernetes resource exploration instead of building a full Freelens clone into Mini-Cloud.

## 7. Deployment status and safety

- No changes were deployed to the live IranVPS host.
- No Kubernetes resources were created or changed.
- No GitHub credentials, signing keys or private tokens were added to the repository.
- Kestra and Kubernetes credentials are configured through environment/secret references, not source files.
- Existing Docker Compose support was not removed.
- The PR is open and should be tested/reviewed before merge or deployment.

## 8. Recommended next execution order

1. Restore self-hosted runner and obtain a green unit-test run.
2. Validate real Git transport from IranVPS.
3. Implement source snapshot handoff plus shared S3-compatible artifact storage.
4. Complete Android build template and the first end-to-end APK acceptance test.
5. Add dashboard UI/API and managed scheduler.
6. Implement Kubernetes long-running service lifecycle and operational observability.


## 9. Follow-up implementation (after the initial report)

The requested continuation deliberately left item #1 (repairing the self-hosted
GitHub Actions runner assignment) untouched. The following implementation work
was added to this same branch and pull request.

### 9.1 Commit-pinned source snapshots

- Added service_modules/source_snapshots.py.
- Exports the exact commit SHA using a temporary bare Git repository and git archive.
- Verifies the fetched commit identity and stores an artifact with SHA-256 metadata.
- Removes the temporary Git repository after export.
- Added a test for exact-commit archive contents.

### 9.2 Shared object storage

- Added an optional boto3-based S3-compatible adapter in service_modules/object_storage.py.
- Source snapshots can be uploaded to a private bucket and receive a 10-minute signed read URL.
- Android APKs can be uploaded under build-artifacts/{source}/{commit}/ with checksum metadata.
- Dashboard artifact listing creates 5-minute signed download URLs on demand.
- SQLite artifact metadata is still local to the API host; this is not yet a multi-replica metadata store.

### 9.3 Kubernetes snapshot staging and Android builder

- Kubernetes Jobs can now create a source-snapshot init container.
- Snapshot URL and checksum are delivered through a namespaced Kubernetes Secret, not argv or plain environment values.
- The init container verifies SHA-256 and rejects absolute/traversal paths, links and device entries before extraction.
- Added an Android Gradle/JDK 17 builder Dockerfile, APK build script and S3 artifact publisher.
- Added a Kestra Android build flow template.
- Added a helper that creates the source Secret and Android Job.
- The builder image still needs to be built with a verified Android command-line-tools checksum, pushed to a registry and pinned by digest.

### 9.4 Dashboard automation UI and APIs

The existing dashboard now includes controls for:
- Registering Git sources and branch/ref.
- Registering Kestra flow references.
- Creating repository/folder include/exclude rules.
- Polling registered Git sources and dispatching matching workflows.
- Submitting an Android build for a full commit SHA.
- Applying a Kubernetes Deployment, ClusterIP Service and optional Ingress, plus listing Jobs and retrieving Job logs.

New API endpoints also expose source/rule/workflow/run lists, shared build artifacts,
Kubernetes Job lists/status/log tails, rollout status, rollback and application deletion. The Kestra callback endpoint
POST /api/build-jobs uses a separate bearer token and creates the signed snapshot
URL only at submission time, avoiding storage of that URL in Kestra inputs.

### 9.5 Managed scheduler

- Added service_modules/scheduler.py.
- Added systemd service and timer units under deploy/systemd.
- The supplied timer polls every two minutes without webhooks or GitHub REST API polling.
- It is a single-host scheduler; multi-replica leader election is not implemented.

### 9.6 Kubernetes long-running service lifecycle

Added Deployment, ClusterIP Service and Ingress apply helpers, rollout status,
rollback and deletion. The dashboard exposes the lifecycle endpoints. The
existing Docker Compose deployment path remains available; arbitrary Compose
files are not automatically translated into Kubernetes resources.

## 10. Current validation and remaining limitations

**No unit test result is claimed as passing.** The GitHub Actions workflow still
targets the self-hosted runner. A recent run for this PR,
https://github.com/mohammad-sherafat-41/mini-cloud/actions/runs/50955527405,
was queued without an assigned runner. Check the Actions page for the current
run because later commits may create additional runs. Runner repair was explicitly excluded from this continuation.
The new code and tests have been committed, but the complete suite still needs
to be executed in a working Python 3.12 environment.

No live Kubernetes resource was created, no Android builder image was built or
pushed, no object-store bucket or Kubernetes Secret was provisioned, and no
end-to-end APK acceptance test was performed.

Remaining work before production:
1. Execute the full unit suite and fix any failures.
2. Build/push the Android image using verified SDK command-line-tools checksum and pin its digest.
3. Provision HTTPS S3-compatible object storage and a least-privilege Kubernetes Secret containing the documented keys.
4. Configure the dashboard environment, Kestra secrets and namespace RBAC.
5. Install the systemd timer on exactly one control-plane host.
6. Add automatic cleanup/rotation for per-build source Secrets and artifact retention/quota policies.
7. Add shared metadata storage or a deliberate replication plan before multiple control-plane replicas.
8. Add an end-to-end acceptance test: Git folder change -> scheduler -> matching rule -> Kestra -> snapshot -> Kubernetes Job -> APK object -> dashboard download.
9. Add production NetworkPolicies, namespace quotas, ingress TLS, image policy enforcement and detailed observability.
10. Implement a separate pinned Flutter builder if Flutter builds are required.

The PR remains a reviewable implementation branch, not a production deployment.
