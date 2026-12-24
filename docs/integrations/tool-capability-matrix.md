# Mini-Cloud Tool Capability Matrix

Audit date: 2026-12-22
Repository: `mohammad-sherafat-41/mini-cloud`

Status values:
- **Implemented**: code is present in the inspected repository.
- **Partial**: foundation exists, but unified registry/gateway/policy integration is missing.
- **Declared only**: capability/provider is named but its implementation is not present.
- **Unverified**: repository files do not establish that the service is installed or reachable in the live environment.

| Tool / subsystem | Evidence in repository | API / interface | UI / route | Status | Next integration action |
|---|---|---|---|---|---|
| Mini-Cloud dashboard | dashboard/server.py | Existing HTTP JSON routes | Main dashboard via Nginx | Implemented, not registered | Internal dashboard adapter and health capabilities |
| Dashboard identity/RBAC | dashboard/auth_db.py | Python helpers | Dashboard login/user management | Partial | Add capability-level policy checks |
| GitHub | dashboard/integrations_db.py | GitHub REST calls | Dashboard integrations UI | Partial | Wrap existing provider functions as adapter |
| GitLab | dashboard/integrations_db.py | GitLab API v4 | Dashboard integrations UI | Partial | Wrap existing provider functions as adapter |
| GitHub Actions runners | dashboard/integrations_db.py, dashboard/server.py | Existing runner dispatch/actions | Dashboard runner panel | Partial | Register runner list/status/dispatch capabilities |
| Docker | dashboard/server.py | Local Docker CLI via fixed status command helpers | Dashboard containers panel | Partial | Internal adapter; avoid arbitrary command execution |
| Kubernetes | dashboard/server.py readiness checks; issues #18/#21/#24 | Readiness shell checks found | No Kubernetes UI route found in inspected Nginx config | Partial / live install unverified | Confirm cluster API endpoint and service account, then adapter |
| Helm | Issue #24 scope | No adapter implementation found in inspected tree | None found | Declared/planned | Implement only through app manager adapter |
| Argo CD | Issue #24 scope | No adapter implementation found | None found | Declared/planned | Confirm selected/installed status before adapter |
| n8n | ai-automation/compose.yaml, mcp-server/server.py | Webhook calls | Nginx /n8n/ | Partial | Register n8n health/workflow/webhook capabilities |
| MCP server | mcp-server/server.py | Streamable HTTP JSON-RPC | Nginx /mcp | Implemented, separate auth/tool catalog | Project registry capabilities through shared policy |
| ActionAsService | service_modules/actions.py | Python API | No dedicated UI found | Partial | Add gateway endpoints and operation audit |
| FunctionAsService | service_modules/functions.py | Docker invocation | No dedicated UI found | Partial | Add RBAC and operation lifecycle |
| DbAsService / SQLite | service_modules/databases.py | Python API | No dedicated UI found | Partial | Register SQLite provider and safe query capability |
| PostgreSQL / MySQL | service_modules/databases.py provider declarations | No connector found | None | Declared only | Implement only when actually deployed/required |
| Redis | service_modules/databases.py provider declarations | No connector found | None | Declared only | Implement only when actually deployed/required |
| Elasticsearch / MongoDB | service_modules/databases.py provider declarations | No connector found | None | Declared only | Implement only when actually deployed/required |
| WorkflowAsService | service_modules/workflows.py | Python API | No dedicated UI found | Partial | Add API/gateway integration and run monitoring |
| Prometheus / Grafana / Loki | No deployment or adapter evidence in inspected tree | Not found | Not found | Unverified | Do not assume installed; inventory live host first |
| Nginx | nginx/server-dashboard.conf | Static reverse proxy config | Dashboard, /mcp, /n8n/ | Partial | Add controlled route model and config validation |

## Integration priority

1. Internal dashboard and health/status capabilities.
2. Existing GitHub/GitLab connections and self-hosted runners.
3. Existing MCP server and n8n.
4. Docker and confirmed Kubernetes API.
5. Action/Function/Workflow/Db service modules.
6. Helm/Argo CD only when selected and installed.
7. Observability and additional databases only after live inventory.

## Notes

- A repository reference or issue describing a tool does not prove that the tool is installed or running.
- The table records repository evidence, not a live SSH audit of easycloud-host.
- Never store credentials in this matrix. Store only secret references in the Tool Registry.
