# Passive Git automation

Mini-Cloud can observe Git repositories without GitHub REST API polling, GitHub webhooks, or a permanent Git server in the Kubernetes cluster.

## Design

- GitHub remains the source of truth.
- The connector uses the Git CLI (fetch, rev-parse, diff) over normal Git transport.
- Each sync uses a temporary bare repository under the system temporary directory. It is removed automatically after the sync.
- Only source metadata, the last observed commit SHA, and deduplicated change events are persisted in the Mini-Cloud SQLite database.
- A build/execution provider may later create a separate short-lived checkout/workspace from the observed commit. The Kubernetes cluster is an execution target, not a repository host.

## Network behavior

Git transport is independent of the GitHub REST API, but it still requires the VPS to reach the repository Git endpoint and download Git objects. A working github.com web page does not prove that smart-HTTP Git fetch works. Diagnose DNS, TLS, Git advertisement and object transfer separately.

For outbound proxy configuration, pass supported environment variables (HTTPS_PROXY, HTTP_PROXY, ALL_PROXY, NO_PROXY) to sync_source. Values are never persisted or printed. For private repositories, use an SSH agent/deploy key or a preconfigured Git credential helper. Do not put credentials in clone URLs.

If direct Git object transfer is blocked, run the connector on an external relay that can reach GitHub and transfer a commit-pinned source snapshot or Git bundle to the execution environment over an authenticated outbound channel. A relay is optional; the Kubernetes cluster still does not need to host a Git server.

## API

~~~python
from service_modules import git_sources

git_sources.initialize()
source = git_sources.add_source(
    "Android app",
    "https://github.com/owner/repository.git",
    ref="main",
)
result = git_sources.sync_source(
    source["id"],
    timeout=120,
    env={"HTTPS_PROXY": "http://proxy.example:3128"},
)
matched = git_sources.matching_paths(
    result["changed_paths"],
    include=["mobile/**"],
    exclude=["**/build/**"],
)
~~~

The example proxy URL is illustrative; do not commit real credentials or secrets.

## Force-push and shallow history

The connector tries to fetch the previous observed commit so it can calculate a precise diff. If that commit is no longer reachable (for example after a force-push or a shallow-history boundary), the event is marked history_rewritten=true. Consumers must perform a full path-rule rescan rather than treating an empty changed-path list as proof that nothing changed.

The initial sync records the baseline SHA and intentionally does not trigger a folder-change event. Operators can explicitly request a baseline build from the dashboard in a later integration.

## Security and operations

- Clone URLs must use HTTPS, HTTP, SSH or Git transport; embedded URL credentials are rejected.
- Local filesystem URLs are disabled by default and only enabled for tests/controlled internal use.
- Git is invoked with argument arrays, never through a shell.
- Remote stderr and URLs are not copied into errors or logs.
- Proxy and SSH environment values are runtime-only and not stored.
- Temporary bare repositories are deleted on success and failure.
- Configure an external scheduler to call sync_source at the desired polling interval. The connector deliberately does not spawn an unmanaged background polling thread.

## Current limitations

- This first adapter supports polling one configured branch/ref at a time.
- It stores source metadata and change events, not repository contents.
- Git LFS objects and submodule materialization are not handled by the metadata sync operation.
- Automatic workflow dispatch, Kubernetes execution and artifact publication are separate integration slices.
