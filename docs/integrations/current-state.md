# Mini-Cloud Current-State Architecture Audit

Audit date: 2026-12-22
Repository: `mohammad-sherafat-41/mini-cloud`
Default branch inspected: `main`

## Executive summary

Mini-Cloud is currently a Python-based server dashboard and infrastructure automation repository. It already contains useful foundations for a unified control plane: SQLite-backed user/session/RBAC/audit helpers, encrypted GitHub/GitLab credentials, runner definitions, service-module registries, an HTTP MCP server, and an Nginx reverse-proxy configuration.

The unified integration platform should extend these foundations. A second backend, second identity system, second secret vault, or parallel workflow engine is not justified by the current repository.

## Verified repository structure

- `dashboard/server.py`: Python standard-library HTTP server, embedded HTML/JS dashboard, server operations, API routes.
- `dashboard/auth_db.py`: SQLite users, password hashing, sessions, role checks and audit events.
- `dashboard/integrations_db.py`: encrypted GitHub/GitLab provider tokens and action-runner configuration.
- `service_modules/store.py`: shared SQLite metadata store.
- `service_modules/actions.py`: action registry and invocation.
- `service_modules/functions.py`: Docker-based function invocation.
- `service_modules/databases.py`: SQLite implementation plus declarations for other provider adapters.
- `service_modules/workflows.py`: sequential persisted workflow definitions and runs.
- `service_modules/mcp_tools.py`: MCP tool projection over enabled actions.
- `mcp-server/server.py`: separate Streamable HTTP MCP server with a hard-coded tool catalog and bearer-token authentication.
- `nginx/server-dashboard.conf`: current Nginx entry point, dashboard proxy, /mcp and /n8n/ routes.
- `tests/test_service_modules.py`: initial tests for action/MCP projection, SQLite and sequential workflows.
- `.github/workflows/service-modules-tests.yml`: tests use a self-hosted Linux x64 runner.

## Current technology and persistence

- Language: Python.
- Dashboard HTTP layer: `http.server` / `BaseHTTPRequestHandler`.
- Persistence: SQLite.
- Dashboard identity database: `DASHBOARD_DB_PATH`, default `/opt/apps/server-dashboard/dashboard.sqlite3`.
- Service-module metadata database: `SERVICE_MODULES_DB_PATH`, default `/opt/apps/server-dashboard/services.sqlite3`.
- Provider credential encryption: AES-GCM using `DASHBOARD_SECRET_KEY` in `dashboard/integrations_db.py`.
- Dashboard passwords: PBKDF2-HMAC-SHA256; sessions store SHA-256 token hashes.
- Frontend: HTML/CSS/JavaScript embedded in `dashboard/server.py`; no separate frontend build system is present in the inspected tree.
- Deployment/proxy: Nginx configuration and Docker Compose for n8n.

## Existing reusable capabilities

| Capability | Existing implementation | Reuse decision |
|---|---|---|
| User/session management | `dashboard/auth_db.py` | Extend existing identity |
| Coarse RBAC | admin/operator/viewer roles | Add resource/capability permission layer |
| Audit events | `audit_events` table | Extend with tool, capability, operation and request IDs |
| Encrypted provider tokens | `dashboard/integrations_db.py` | Reuse encryption approach; unify credential references carefully |
| GitHub/GitLab integrations | integrations DB and runner dispatch | Wrap/reuse as provider adapters |
| Server health and Docker inventory | `get_status()` in dashboard server | Expose as registered internal tool capabilities |
| Action registry | `service_modules/actions.py` | Reuse as action execution engine |
| Function runtime | `service_modules/functions.py` | Reuse; review isolation and operational limits |
| Database registry | `service_modules/databases.py` | Reuse SQLite; remote providers remain unimplemented |
| Workflow registry | `service_modules/workflows.py` | Reuse sequential engine; do not introduce another workflow engine |
| MCP action projection | `service_modules/mcp_tools.py` | Reuse as capability projection, but unify auth/dispatch |
| MCP HTTP transport | `mcp-server/server.py` | Extend incrementally; currently hard-coded tool catalog |
| UI proxy | Nginx /mcp and /n8n/ locations | Reuse Nginx; add registry-controlled route generation |

## Gaps against Issue #25

1. No central Tool Registry or Capability Registry exists.
2. No provider-neutral adapter contract exists.
3. No unified gateway routes all tool operations through shared authorization and audit.
4. RBAC is coarse-grained; there are no per-tool, per-capability or per-project scopes in the current role model.
5. The MCP server uses a separate bearer-token gate and hard-coded tool catalog; dashboard identity and capability policies are not yet shared end-to-end.
6. Existing Nginx proxy locations are static configuration, not generated from a registered tool-route model.
7. No generic operation/job state model for asynchronous tool operations exists.
8. No normalized cross-provider event/webhook registry exists.
9. Tool health and capability status are not persisted in a common registry.
10. No integration manifest schema or adapter contract test suite exists.

## Important implementation risks discovered

- `dashboard/server.py` contains shell-command execution helpers and many operational routes. New integration code should not expand arbitrary shell execution. Prefer provider APIs and fixed command argument arrays.
- `dashboard/integrations_db.py` has an existing encrypted token store. New tool integrations must not introduce plaintext tokens or a competing credential system.
- Dashboard and service modules currently use separate SQLite database files. Avoid cross-database assumptions; choose one owner for new registry data and document references to existing identities/credentials.
- MCP has its own authentication model. Do not expose new operations until authorization parity and operation classification are implemented.
- Nginx currently exposes /mcp and /n8n/ with `auth_basic off`; these endpoints rely on their own application authentication. Any new upstream UI routes must enforce explicit access policy and must not become an open proxy.
- Function execution uses Docker isolation, but its source registration and execution permissions are not yet wired to dashboard RBAC.
- Database providers other than SQLite are declared but not implemented.
- Workflow execution is sequential and currently lacks cancellation, retry policy and step-level durable state beyond final run result.

## Recommended target architecture for this repository

Keep the existing Python dashboard as the control plane.

Add a new package:
```
integration_platform/
  __init__.py
  registry/
    models.py
    repository.py
    manifests.py
    service.py
  adapters/
    base.py
    registry.py
    internal_dashboard.py
    github.py
    gitlab.py
    kubernetes.py
    docker.py
    n8n.py
  gateway/
    service.py
    policy.py
    outbound.py
    redaction.py
  operations/
    models.py
    repository.py
    service.py
  events/
    models.py
    repository.py
    service.py
  proxy/
    models.py
    nginx.py
  api/
    routes.py
schemas/
  tool-integration-manifest.schema.json
docs/integrations/
  current-state.md
  tool-capability-matrix.md
  authoring-adapter.md
```

This is a target proposal, not a claim that these paths already exist. Keep existing service_modules and dashboard packages intact; add compatibility wrappers rather than moving files in the first iteration.

## Delivery sequence

1. Implement Tool Registry and manifest validation using SQLite and existing project conventions.
2. Implement adapter contract and an internal-dashboard adapter first.
3. Add a gateway that enforces existing identity/RBAC and writes audit records.
4. Register existing GitHub/GitLab and runner capabilities through wrappers around current code.
5. Add dashboard API and dynamic tool list UI.
6. Add MCP projection through the same registry/gateway, then retire duplicate hard-coded definitions gradually.
7. Add Nginx route model/controller only after access-control design and tests.
8. Integrate Kubernetes, Docker, n8n and other providers according to verified deployment inventory.

## Explicit non-goals

- Do not replace Python dashboard with a new framework as part of this initiative.
- Do not replace SQLite before a measured need.
- Do not install every candidate infrastructure product.
- Do not duplicate ActionAsService, WorkflowAsService, FunctionAsService, DbAsService or n8n.
- Do not create a generic arbitrary-URL proxy or unrestricted shell adapter.
