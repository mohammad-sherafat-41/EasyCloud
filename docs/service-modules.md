# Service Modules Foundation

This branch introduces the first composable service-module foundation. Modules are Python packages under `service_modules/` and share a metadata SQLite database configured with `SERVICE_MODULES_DB_PATH`.

## Modules and current implementation status

| Module | Initial implementation |
|---|---|
| ActionAsService | Persistent action registry, enable/disable, JSON input checks, echo and FunctionAsService handlers |
| FunctionAsService | Runtime registry for Python, Node.js, C#, Go, C++ and PHP; Docker-isolated invocation adapter |
| DbAsService | Working SQLite adapter; PostgreSQL, MySQL, Redis, Elasticsearch and MongoDB capability declarations awaiting connector adapters |
| WorkflowAsService | Local sequential workflows plus Kestra-backed external flow registration, execution tracking, refresh and cancellation |
| McpAsService | MCP tool discovery and invocation projection over enabled actions; transport integration is a follow-up |
| Passive Git Connector | Git CLI polling, commit cursor, changed-path diff, proxy/SSH-agent support, temporary bare workspaces |
| Repository Automation | Include/exclude folder rules, event deduplication and workflow dispatch |
| Kubernetes Execution | Isolated Job creation, verified source snapshot init container, short-lived snapshot Secret, Android Job helper, resource bounds, logs/status and TTL cleanup |
| Artifact Manager | Local filesystem backend, SQLite metadata, atomic writes, SHA-256 and owner-scoped access; optional S3-compatible object upload and presigned reads |
| Source Snapshots | Exact commit SHA fetch, git archive export, artifact checksum and optional shared-object upload |

## Configuration

- `SERVICE_MODULES_DB_PATH`: module metadata database (default `/opt/apps/server-dashboard/services.sqlite3`).
- `FUNCTIONS_ROOT`: trusted function source root (default `/opt/apps/server-dashboard/functions`).
- `SERVICE_DATABASE_ROOT`: SQLite data root (default `/opt/apps/server-dashboard/data`).

Initialize metadata with:

```python
from service_modules import store
store.initialize()
```

## Function execution security

Function execution uses Docker with network disabled, a read-only source mount/root filesystem, dropped Linux capabilities, no-new-privileges, a non-root UID, PID/memory/CPU limits and a hard timeout. Docker must be installed. Runtime images may need to be pulled before first use. C++ compilation uses a temporary writable container path. Function source must be staged beneath `FUNCTIONS_ROOT`; this first slice does not fetch arbitrary repositories or install arbitrary dependencies.

Never expose the Docker socket or function source root to untrusted users. Review runtime images and apply host-level container security controls. Function registration is not yet wired to dashboard RBAC APIs.

## Database security

The initial SQLite adapter constrains database paths to `SERVICE_DATABASE_ROOT`, parameterizes values, defaults to read-only statement classes, and caps returned rows. Writes require an explicit `allow_write=True` permission decision by the caller. Provider-specific SQL dialects and secret-backed remote connection profiles are not implemented yet.

## Workflow and MCP

Workflows run sequentially and persist status/results. Retry policies, cancellation, parallel branches and role-aware API endpoints are future increments. MCP functions provide tool descriptors and dispatch but do not yet create a network listener; wire them into the existing MCP server after authentication/authorization integration.

## Automation platform integrations

The Git connector, repository automation, Kestra adapter, Kubernetes Job provider and artifact manager are documented separately:
- [Passive Git](passive-git-automation.md)
- [Repository/folder automation](repository-folder-automation.md)
- [Kestra](kestra-integration.md)
- [Kubernetes Jobs](kubernetes-execution.md)
- [Artifacts](artifact-storage.md)
- [Commit-pinned source snapshots](source-snapshot-handoff.md)
- [S3-compatible object storage](object-storage.md)
- [Android builder image](../build-images/android/README.md)

The Git connector intentionally does not store a permanent repository mirror. The current artifact backend is local filesystem storage; use a shared S3-compatible backend before running multiple control-plane replicas. Kubernetes execution currently shells out to kubectl and requires a least-privilege kubeconfig/context.

## Run tests

```bash
python -m unittest discover -s tests -v
```
