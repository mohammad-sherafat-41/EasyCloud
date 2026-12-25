# Infra Auto Setup (`easycloud-host`)

Infrastructure automation, Projects/Services Dashboard, MCP Server, n8n AI workflow automation, and AI agent connector guides (`ChatGPT`, `Claude`, `Gemini`) for `easycloud-host`.

## Dashboard UI Guide & Screenshots

See [Dashboard UI Guide](docs/ui-guide.md) for visual walkthroughs and screenshots of the Overview, 4-level Card-First App Workspace, Namespace selector, and Resource Management cards.


## Dashboard access control

The dashboard now supports SQLite-backed accounts, admin/operator/viewer roles, session cookies and audit events. See [Dashboard authentication and access control](docs/dashboard-auth.md) for bootstrap and deployment instructions.


## GitHub / GitLab action runners

The dashboard supports encrypted provider credentials and custom GitHub Actions / GitLab CI runner definitions. See [Dashboard action runners](docs/dashboard-action-runners.md) for encryption-key setup, provider permissions and API usage.

## Service modules foundation

Composable ActionAsService, FunctionAsService, DbAsService, WorkflowAsService and MCP tool adapters are being introduced. See [Service Modules Foundation](docs/service-modules.md) for implementation status, configuration, security boundaries and tests.


## Passive Git automation and execution platform

The automation foundations now include:
- Passive Git synchronization without GitHub REST API polling: [design and operations](docs/passive-git-automation.md).
- Repository/folder path rules and workflow dispatch: [automation rules](docs/repository-folder-automation.md).
- Kestra REST adapter behind WorkflowAsService: [Kestra integration](docs/kestra-integration.md).
- Isolated Kubernetes Job execution: [Kubernetes execution provider](docs/kubernetes-execution.md).
- Local artifact storage with checksums and metadata: [artifact storage](docs/artifact-storage.md).
- Commit-pinned source snapshots and secure handoff: [source snapshots](docs/source-snapshot-handoff.md).
- Optional S3/MinIO object storage: [object storage](docs/object-storage.md).
- Android Gradle builder image and Kestra flow: [Android builder](build-images/android/README.md).
- Dashboard automation APIs and Kubernetes app lifecycle: [API guide](docs/dashboard-automation-api.md).
- Managed two-minute passive Git poller: [scheduler](docs/scheduler.md).

The cluster is an execution/runtime target, not a persistent Git repository host. Source synchronization uses temporary workspaces and stores only commit metadata/events.
