"""Unified MCP tool, resource, and prompt registry covering all EasyCloud domains."""
from __future__ import annotations

import shutil
import urllib.parse
from pathlib import Path
from typing import Any, Callable

from . import (
    actions,
    app_workspace,
    apps,
    artifacts,
    automation,
    databases,
    deploy_targets,
    functions,
    git_sources,
    kestra,
    kubernetes,
    mcp_tools,
    object_storage,
    source_snapshots,
    stack_detect,
    store,
    workflows,
)

ROLE_PERMISSIONS = {
    "admin": {"read", "projects:write", "services:write", "deploy", "artifacts:write", "settings:write", "users:write"},
    "operator": {"read", "projects:write", "services:write", "deploy", "artifacts:write"},
    "viewer": {"read"},
}


def _ensure_stores_initialized() -> None:
    store.initialize()
    apps.initialize()
    actions.initialize()
    functions.initialize()
    databases.initialize()
    workflows.initialize()
    git_sources.initialize()
    automation.initialize()
    artifacts.initialize()


def _tool(
    name: str,
    domain: str,
    description: str,
    properties: dict[str, Any],
    *,
    required: list[str] | None = None,
    read_only: bool = False,
    destructive: bool = False,
    requires_approval: bool = False,
    permission: str = "read",
    handler: Callable[[dict[str, Any], dict[str, Any]], Any],
) -> dict[str, Any]:
    schema: dict[str, Any] = {"type": "object", "properties": properties}
    if required:
        schema["required"] = required
    if not properties:
        schema["additionalProperties"] = False
    return {
        "name": name,
        "domain": domain,
        "description": description,
        "inputSchema": schema,
        "annotations": {
            "readOnlyHint": read_only,
            "destructiveHint": destructive,
        },
        "permission": permission,
        "requiresApproval": requires_approval or destructive,
        "handler": handler,
    }


def _preflight_doctor(_args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    dash_req = ctx["dash_req"]
    status = dash_req("/api/status")
    cli_tools = {t: bool(shutil.which(t)) for t in ("docker", "kubectl", "k3s", "git", "python3")}
    return {
        "dashboard_reachable": True,
        "cli_tools": cli_tools,
        "system": status.get("system", {}),
        "services": status.get("services", {}),
        "kubernetes": status.get("kubernetes", {}),
    }


def _static_tools() -> list[dict[str, Any]]:
    return [
        # 1. System & Preflight
        _tool(
            "server_status",
            "system",
            "Get VPS system resources (RAM, disk, load), systemd services, k8s readiness, and Docker containers.",
            {},
            read_only=True,
            permission="read",
            handler=lambda _a, ctx: ctx["dash_req"]("/api/status"),
        ),
        _tool(
            "preflight_doctor",
            "system",
            "Run host diagnostics checking dashboard reachability, Docker/Kubernetes/Git CLI availability, and system health.",
            {},
            read_only=True,
            permission="read",
            handler=_preflight_doctor,
        ),
        # 2. Projects & Compose Services
        _tool(
            "list_projects",
            "projects",
            "List all configured projects and compose services along with available GitHub repositories.",
            {},
            read_only=True,
            permission="read",
            handler=lambda _a, ctx: ctx["dash_req"]("/api/projects"),
        ),
        _tool(
            "add_project",
            "projects",
            "Create a new project container to organize services.",
            {
                "name": {"type": "string", "description": "Project display name"},
                "description": {"type": "string", "description": "Optional project description"},
            },
            required=["name"],
            permission="projects:write",
            handler=lambda a, ctx: ctx["dash_req"]("/api/projects", "POST", a),
        ),
        _tool(
            "delete_project",
            "projects",
            "Delete a project by projectId.",
            {"projectId": {"type": "string"}},
            required=["projectId"],
            destructive=True,
            requires_approval=True,
            permission="projects:write",
            handler=lambda a, ctx: ctx["dash_req"]("/api/projects?id=" + urllib.parse.quote(str(a["projectId"])), "DELETE"),
        ),
        _tool(
            "add_service",
            "projects",
            "Add a compose service to a project from a GitHub repo, branch, and port.",
            {
                "projectId": {"type": "string"},
                "name": {"type": "string"},
                "repo": {"type": "string"},
                "branch": {"type": "string"},
                "port": {"type": "string"},
            },
            required=["projectId", "name", "repo"],
            permission="services:write",
            handler=lambda a, ctx: ctx["dash_req"]("/api/services", "POST", a),
        ),
        _tool(
            "delete_service",
            "projects",
            "Remove a service from a project.",
            {"projectId": {"type": "string"}, "serviceId": {"type": "string"}},
            required=["projectId", "serviceId"],
            destructive=True,
            requires_approval=True,
            permission="services:write",
            handler=lambda a, ctx: ctx["dash_req"](
                f"/api/services?projectId={urllib.parse.quote(str(a['projectId']))}&serviceId={urllib.parse.quote(str(a['serviceId']))}",
                "DELETE",
            ),
        ),
        _tool(
            "deploy_service",
            "projects",
            "Deploy a service in a project from its configured GitHub repository and branch using git + docker compose.",
            {"projectId": {"type": "string"}, "serviceId": {"type": "string"}},
            required=["projectId", "serviceId"],
            permission="deploy",
            handler=lambda a, ctx: ctx["dash_req"]("/api/services/deploy", "POST", a),
        ),
        _tool(
            "service_action",
            "projects",
            "Run restart, stop, or logs on a configured compose service.",
            {
                "projectId": {"type": "string"},
                "serviceId": {"type": "string"},
                "action": {"type": "string", "enum": ["restart", "stop", "logs"]},
            },
            required=["projectId", "serviceId", "action"],
            permission="deploy",
            handler=lambda a, ctx: ctx["dash_req"]("/api/services/action", "POST", a),
        ),
        # 3. Repos & Stack Detection
        _tool(
            "list_repos",
            "repos",
            "List or search available GitHub repositories.",
            {"query": {"type": "string", "description": "Optional substring filter"}},
            read_only=True,
            permission="read",
            handler=lambda a, ctx: {
                "repos": [
                    r
                    for r in ctx["dash_req"]("/api/projects").get("repos", [])
                    if not str(a.get("query", "")).strip()
                    or str(a.get("query", "")).strip().lower() in str(r.get("repo", "")).lower()
                ]
            },
        ),
        _tool(
            "detect_stack",
            "repos",
            "Detect project stack (Next.js, Flutter, Android Gradle, Docker Compose, Node API, etc.) in a local directory.",
            {"workdir": {"type": "string", "description": "Local workspace path"}},
            required=["workdir"],
            read_only=True,
            permission="read",
            handler=lambda a, _ctx: stack_detect.detect_project_stack(a["workdir"]),
        ),
        # 4. Normalized Apps
        _tool(
            "list_apps",
            "apps",
            "List normalized EasyCloud applications.",
            {
                "tenant_id": {"type": "integer"},
                "target_type": {"type": "string", "enum": ["k8s", "vm_compose"]},
            },
            read_only=True,
            permission="read",
            handler=lambda a, _ctx: {"apps": apps.list_apps(tenant_id=a.get("tenant_id"), target_type=a.get("target_type"))},
        ),
        _tool(
            "get_app",
            "apps",
            "Get details for a normalized application by app_id.",
            {"app_id": {"type": "string"}},
            required=["app_id"],
            read_only=True,
            permission="read",
            handler=lambda a, _ctx: {"app": apps.get_app(a["app_id"])},
        ),
        _tool(
            "create_app",
            "apps",
            "Create a normalized application targeting Kubernetes or VM Compose.",
            {
                "name": {"type": "string"},
                "source_type": {"type": "string", "enum": ["git", "docker_image", "helm", "manifest", "compose"]},
                "source_config": {"type": "object"},
                "target_type": {"type": "string", "enum": ["k8s", "vm_compose"]},
                "target_config": {"type": "object"},
                "display_name": {"type": "string"},
                "domain": {"type": "string"},
                "tls_enabled": {"type": "boolean"},
                "runtime_config": {"type": "object"},
            },
            required=["name", "source_type", "source_config", "target_type"],
            permission="projects:write",
            handler=lambda a, _ctx: apps.create_app(**a),
        ),
        _tool(
            "delete_app",
            "apps",
            "Delete a normalized application by app_id.",
            {"app_id": {"type": "string"}},
            required=["app_id"],
            destructive=True,
            requires_approval=True,
            permission="projects:write",
            handler=lambda a, _ctx: {"deleted": apps.delete_app(a["app_id"])},
        ),
        _tool(
            "deploy_app",
            "apps",
            "Deploy a normalized application (or generate manifests with dry_run=true).",
            {"app_id": {"type": "string"}, "dry_run": {"type": "boolean"}},
            required=["app_id"],
            permission="deploy",
            handler=lambda a, _ctx: deploy_targets.deploy_app(a["app_id"], dry_run=bool(a.get("dry_run", True))),
        ),
        # 5. Kubernetes & Jobs
        _tool(
            "k8s_list_services",
            "kubernetes",
            "List live Kubernetes pods, services, ingresses, PVCs, and resource usage.",
            {"app_filter": {"type": "string"}},
            read_only=True,
            permission="read",
            handler=lambda a, _ctx: app_workspace.get_live_k8s_services(a.get("app_filter", "")),
        ),
        _tool(
            "k8s_control_service",
            "kubernetes",
            "Control a Kubernetes service: logs, restart, scale, or delete.",
            {
                "name": {"type": "string"},
                "namespace": {"type": "string"},
                "action": {"type": "string", "enum": ["logs", "restart", "scale", "delete"]},
                "replicas": {"type": "integer"},
            },
            required=["name", "namespace", "action"],
            destructive=False,
            permission="deploy",
            handler=lambda a, _ctx: app_workspace.control_k8s_service(
                a["name"], a["namespace"], a["action"], replicas=a.get("replicas")
            ),
        ),
        _tool(
            "k8s_apply_app",
            "kubernetes",
            "Apply a full Kubernetes application (Deployment, Service, optional Ingress).",
            {
                "name": {"type": "string"},
                "namespace": {"type": "string"},
                "image": {"type": "string"},
                "port": {"type": "integer"},
                "replicas": {"type": "integer"},
                "host": {"type": "string"},
            },
            required=["name", "namespace", "image", "port"],
            permission="deploy",
            handler=lambda a, _ctx: kubernetes.apply_application(
                a["name"],
                a["namespace"],
                a["image"],
                int(a["port"]),
                replicas=int(a.get("replicas", 1)),
                host=a.get("host"),
            ),
        ),
        _tool(
            "k8s_rollout_status",
            "kubernetes",
            "Check Kubernetes deployment rollout status.",
            {"name": {"type": "string"}, "namespace": {"type": "string"}, "timeout_seconds": {"type": "integer"}},
            required=["name", "namespace"],
            read_only=True,
            permission="read",
            handler=lambda a, _ctx: kubernetes.rollout_status(
                a["name"], a["namespace"], timeout_seconds=int(a.get("timeout_seconds", 60))
            ),
        ),
        _tool(
            "k8s_rollback",
            "kubernetes",
            "Rollback a Kubernetes deployment to the previous revision.",
            {"name": {"type": "string"}, "namespace": {"type": "string"}},
            required=["name", "namespace"],
            destructive=True,
            requires_approval=True,
            permission="deploy",
            handler=lambda a, _ctx: kubernetes.rollback_deployment(a["name"], a["namespace"]),
        ),
        _tool(
            "k8s_delete_app",
            "kubernetes",
            "Delete a Kubernetes application (Deployment, Service, Ingress).",
            {"name": {"type": "string"}, "namespace": {"type": "string"}},
            required=["name", "namespace"],
            destructive=True,
            requires_approval=True,
            permission="deploy",
            handler=lambda a, _ctx: kubernetes.delete_application(a["name"], a["namespace"]),
        ),
        _tool(
            "k8s_list_jobs",
            "kubernetes",
            "List Kubernetes jobs in a namespace.",
            {"namespace": {"type": "string"}, "limit": {"type": "integer"}},
            required=["namespace"],
            read_only=True,
            permission="read",
            handler=lambda a, _ctx: kubernetes.list_jobs(a["namespace"], limit=int(a.get("limit", 100))),
        ),
        _tool(
            "k8s_get_job_logs",
            "kubernetes",
            "Fetch logs for a Kubernetes job.",
            {"name": {"type": "string"}, "namespace": {"type": "string"}, "tail_lines": {"type": "integer"}},
            required=["name", "namespace"],
            read_only=True,
            permission="read",
            handler=lambda a, _ctx: kubernetes.get_job_logs(
                a["name"], a["namespace"], tail_lines=int(a.get("tail_lines", 500))
            ),
        ),
        _tool(
            "k8s_build_android",
            "kubernetes",
            "Trigger an isolated Kubernetes Android APK build job via dashboard automation.",
            {"source_id": {"type": "string"}, "ref": {"type": "string"}, "app_name": {"type": "string"}},
            required=["source_id"],
            permission="deploy",
            handler=lambda a, ctx: ctx["dash_req"]("/api/automation/build-android", "POST", a),
        ),
        _tool(
            "k8s_delete_job",
            "kubernetes",
            "Delete a Kubernetes job.",
            {"name": {"type": "string"}, "namespace": {"type": "string"}},
            required=["name", "namespace"],
            destructive=True,
            requires_approval=True,
            permission="deploy",
            handler=lambda a, _ctx: kubernetes.delete_job(a["name"], a["namespace"]),
        ),
        # 6. Databases
        _tool(
            "db_list_connections",
            "databases",
            "List registered database connections.",
            {},
            read_only=True,
            permission="read",
            handler=lambda _a, _ctx: {"connections": databases.list_connections()},
        ),
        _tool(
            "db_register_connection",
            "databases",
            "Register a database connection (sqlite, postgresql, mysql, redis, etc.).",
            {"name": {"type": "string"}, "provider": {"type": "string"}, "config": {"type": "object"}},
            required=["name", "provider", "config"],
            permission="settings:write",
            handler=lambda a, _ctx: databases.register(a["name"], a["provider"], a["config"]),
        ),
        _tool(
            "db_query",
            "databases",
            "Execute a SQL query on a registered database connection (read-only by default; allow_write=true requires approval).",
            {
                "connection_id": {"type": "string"},
                "sql": {"type": "string"},
                "params": {"type": "array"},
                "allow_write": {"type": "boolean"},
            },
            required=["connection_id", "sql"],
            requires_approval=True,
            permission="deploy",
            handler=lambda a, _ctx: databases.query(
                a["connection_id"], a["sql"], params=a.get("params"), allow_write=bool(a.get("allow_write", False))
            ),
        ),
        # 7. Functions
        _tool(
            "fn_list",
            "functions",
            "List registered serverless functions.",
            {},
            read_only=True,
            permission="read",
            handler=lambda _a, _ctx: {"functions": functions.list_functions()},
        ),
        _tool(
            "fn_register",
            "functions",
            "Register a sandboxed function (python, nodejs, php, go, csharp, cpp).",
            {
                "name": {"type": "string"},
                "runtime": {"type": "string"},
                "source_path": {"type": "string"},
                "entrypoint": {"type": "string"},
                "timeout_seconds": {"type": "integer"},
                "memory_mb": {"type": "integer"},
            },
            required=["name", "runtime", "source_path", "entrypoint"],
            permission="services:write",
            handler=lambda a, _ctx: functions.register(
                a["name"],
                a["runtime"],
                a["source_path"],
                a["entrypoint"],
                timeout_seconds=int(a.get("timeout_seconds", 30)),
                memory_mb=int(a.get("memory_mb", 128)),
            ),
        ),
        _tool(
            "fn_invoke",
            "functions",
            "Invoke a sandboxed Docker function with optional JSON payload.",
            {"function_id": {"type": "string"}, "payload": {"type": "object"}},
            required=["function_id"],
            requires_approval=True,
            permission="deploy",
            handler=lambda a, _ctx: functions.invoke(a["function_id"], a.get("payload")),
        ),
        # 8. Workflows & Kestra
        _tool(
            "wf_list",
            "workflows",
            "List registered EasyCloud and Kestra workflows.",
            {},
            read_only=True,
            permission="read",
            handler=lambda _a, _ctx: {"workflows": workflows.list_workflows()},
        ),
        _tool(
            "wf_register",
            "workflows",
            "Register a sequential action workflow.",
            {"name": {"type": "string"}, "definition": {"type": "object"}},
            required=["name", "definition"],
            permission="services:write",
            handler=lambda a, _ctx: workflows.register(a["name"], a["definition"]),
        ),
        _tool(
            "wf_run",
            "workflows",
            "Execute a registered workflow.",
            {"workflow_id": {"type": "string"}, "inputs": {"type": "object"}},
            required=["workflow_id"],
            permission="deploy",
            handler=lambda a, _ctx: workflows.run(a["workflow_id"], a.get("inputs")),
        ),
        _tool(
            "kestra_health",
            "workflows",
            "Check Kestra workflow engine health.",
            {},
            read_only=True,
            permission="read",
            handler=lambda _a, _ctx: kestra.health(),
        ),
        _tool(
            "kestra_create_flow",
            "workflows",
            "Create or update a Kestra flow from YAML source.",
            {"yaml_source": {"type": "string"}},
            required=["yaml_source"],
            permission="services:write",
            handler=lambda a, _ctx: kestra.create_flow(a["yaml_source"]),
        ),
        _tool(
            "kestra_trigger",
            "workflows",
            "Trigger a Kestra flow execution.",
            {"namespace": {"type": "string"}, "flow_id": {"type": "string"}, "inputs": {"type": "object"}},
            required=["namespace", "flow_id"],
            permission="deploy",
            handler=lambda a, _ctx: kestra.trigger(a["namespace"], a["flow_id"], a.get("inputs")),
        ),
        _tool(
            "kestra_execution_status",
            "workflows",
            "Get Kestra execution status by execution_id.",
            {"execution_id": {"type": "string"}},
            required=["execution_id"],
            read_only=True,
            permission="read",
            handler=lambda a, _ctx: kestra.get_execution(a["execution_id"]),
        ),
        _tool(
            "kestra_cancel_execution",
            "workflows",
            "Cancel a running Kestra execution.",
            {"execution_id": {"type": "string"}},
            required=["execution_id"],
            destructive=True,
            requires_approval=True,
            permission="deploy",
            handler=lambda a, _ctx: kestra.cancel_execution(a["execution_id"]),
        ),
        # 9. Git Sources, Automation & Scheduler
        _tool(
            "git_list_sources",
            "automation",
            "List passive Git sources configured for polling.",
            {},
            read_only=True,
            permission="read",
            handler=lambda _a, _ctx: {"sources": git_sources.list_sources()},
        ),
        _tool(
            "git_add_source",
            "automation",
            "Register a passive Git source URL and branch.",
            {"name": {"type": "string"}, "clone_url": {"type": "string"}, "ref": {"type": "string"}},
            required=["name", "clone_url"],
            permission="projects:write",
            handler=lambda a, _ctx: git_sources.add_source(a["name"], a["clone_url"], ref=a.get("ref", "main")),
        ),
        _tool(
            "git_sync_source",
            "automation",
            "Sync a passive Git source and detect changed files.",
            {"source_id": {"type": "string"}},
            required=["source_id"],
            permission="deploy",
            handler=lambda a, _ctx: git_sources.sync_source(a["source_id"]),
        ),
        _tool(
            "automation_list_rules",
            "automation",
            "List repository automation rules.",
            {"source_id": {"type": "string"}},
            read_only=True,
            permission="read",
            handler=lambda a, _ctx: {"rules": automation.list_rules(source_id=a.get("source_id"))},
        ),
        _tool(
            "automation_add_rule",
            "automation",
            "Add a path-based automation rule linking a Git source to a workflow.",
            {
                "source_id": {"type": "string"},
                "name": {"type": "string"},
                "workflow_id": {"type": "string"},
                "include": {"type": "array", "items": {"type": "string"}},
                "exclude": {"type": "array", "items": {"type": "string"}},
            },
            required=["source_id", "name", "workflow_id"],
            permission="services:write",
            handler=lambda a, _ctx: automation.add_rule(
                a["source_id"], a["name"], a["workflow_id"], include=a.get("include"), exclude=a.get("exclude")
            ),
        ),
        _tool(
            "automation_poll_all",
            "automation",
            "Poll all enabled Git sources and trigger matching automation rules.",
            {},
            permission="deploy",
            handler=lambda _a, _ctx: automation.poll_all_sources(),
        ),
        _tool(
            "automation_list_runs",
            "automation",
            "List recent automation rule runs.",
            {"rule_id": {"type": "string"}, "limit": {"type": "integer"}},
            read_only=True,
            permission="read",
            handler=lambda a, _ctx: {"runs": automation.list_runs(rule_id=a.get("rule_id"), limit=int(a.get("limit", 100)))},
        ),
        # 10. Artifacts, Snapshots & Object Storage
        _tool(
            "artifact_list",
            "artifacts",
            "List stored build artifacts.",
            {"owner": {"type": "string"}, "limit": {"type": "integer"}},
            read_only=True,
            permission="read",
            handler=lambda a, _ctx: {"artifacts": artifacts.list_artifacts(owner=a.get("owner"), limit=int(a.get("limit", 100)))},
        ),
        _tool(
            "artifact_delete",
            "artifacts",
            "Delete a stored artifact by artifact_id.",
            {"artifact_id": {"type": "string"}},
            required=["artifact_id"],
            destructive=True,
            requires_approval=True,
            permission="artifacts:write",
            handler=lambda a, _ctx: {"deleted": artifacts.delete_artifact(a["artifact_id"])},
        ),
        _tool(
            "snapshot_create",
            "artifacts",
            "Create a commit-pinned git archive source snapshot.",
            {"source_id": {"type": "string"}, "commit_sha": {"type": "string"}},
            required=["source_id", "commit_sha"],
            permission="artifacts:write",
            handler=lambda a, _ctx: source_snapshots.create_snapshot(a["source_id"], a["commit_sha"]),
        ),
        _tool(
            "s3_list_objects",
            "artifacts",
            "List objects in configured S3/MinIO object storage.",
            {"prefix": {"type": "string"}, "limit": {"type": "integer"}},
            read_only=True,
            permission="read",
            handler=lambda a, _ctx: {
                "enabled": object_storage.enabled(),
                "objects": object_storage.list_objects(
                    prefix=a.get("prefix", "build-artifacts/"), limit=int(a.get("limit", 100))
                )
                if object_storage.enabled()
                else [],
            },
        ),
        _tool(
            "s3_presign_get",
            "artifacts",
            "Generate a presigned download URL for an S3/MinIO object.",
            {"object_key": {"type": "string"}, "expires_seconds": {"type": "integer"}},
            required=["object_key"],
            read_only=True,
            permission="read",
            handler=lambda a, _ctx: {
                "url": object_storage.presign_get(a["object_key"], expires_seconds=int(a.get("expires_seconds", 600)))
            },
        ),
        _tool(
            "s3_delete_object",
            "artifacts",
            "Delete an object from S3/MinIO storage.",
            {"object_key": {"type": "string"}},
            required=["object_key"],
            destructive=True,
            requires_approval=True,
            permission="artifacts:write",
            handler=lambda a, _ctx: {"deleted": object_storage.delete_object(a["object_key"])},
        ),
        # 11. Actions & Integration Gateway
        _tool(
            "action_list",
            "gateway",
            "List registered ActionAsService actions.",
            {},
            read_only=True,
            permission="read",
            handler=lambda _a, _ctx: {"actions": actions.list_actions()},
        ),
        _tool(
            "action_register",
            "gateway",
            "Register a new ActionAsService action.",
            {
                "name": {"type": "string"},
                "handler": {"type": "string"},
                "description": {"type": "string"},
                "input_schema": {"type": "object"},
            },
            required=["name", "handler"],
            permission="settings:write",
            handler=lambda a, _ctx: actions.register(
                a["name"], a["handler"], description=a.get("description", ""), input_schema=a.get("input_schema")
            ),
        ),
        _tool(
            "action_toggle",
            "gateway",
            "Enable or disable an ActionAsService action.",
            {"action_id": {"type": "string"}, "enabled": {"type": "boolean"}},
            required=["action_id", "enabled"],
            permission="settings:write",
            handler=lambda a, _ctx: actions.set_enabled(a["action_id"], bool(a["enabled"])),
        ),
        _tool(
            "gateway_list_tools",
            "gateway",
            "List external tools and capabilities registered in integration_platform.",
            {},
            read_only=True,
            permission="read",
            handler=lambda _a, ctx: ctx["dash_req"]("/api/tools"),
        ),
        _tool(
            "gateway_invoke",
            "gateway",
            "Invoke an integration_platform tool capability via the dashboard gateway.",
            {
                "toolId": {"type": "string"},
                "capabilityId": {"type": "string"},
                "inputs": {"type": "object"},
                "projectId": {"type": "string"},
                "approvalGranted": {"type": "boolean"},
            },
            required=["toolId", "capabilityId"],
            requires_approval=True,
            permission="deploy",
            handler=lambda a, ctx: ctx["dash_req"](
                f"/api/tools/{urllib.parse.quote(str(a['toolId']))}/operations/{urllib.parse.quote(str(a['capabilityId']))}",
                "POST",
                {
                    "inputs": a.get("inputs") or {},
                    "projectId": a.get("projectId", ""),
                    "approvalGranted": bool(a.get("approvalGranted", True)),
                },
            ),
        ),
        _tool(
            "gateway_operation_status",
            "gateway",
            "Get status of an async integration_platform operation.",
            {"operationId": {"type": "string"}},
            required=["operationId"],
            read_only=True,
            permission="read",
            handler=lambda a, ctx: ctx["dash_req"](f"/api/operations/{urllib.parse.quote(str(a['operationId']))}"),
        ),
        # 12. AI/n8n, Users, Integrations, Runners & Audit
        _tool(
            "trigger_n8n_webhook",
            "ai_automation",
            "Trigger an n8n webhook workflow by webhook path.",
            {"webhookPath": {"type": "string"}, "payload": {"type": "object"}},
            required=["webhookPath"],
            permission="deploy",
            handler=lambda a, ctx: ctx["n8n_webhook"](a["webhookPath"], a.get("payload") or {}),
        ),
        _tool(
            "n8n_action",
            "ai_automation",
            "Restart n8n container or fetch n8n container logs.",
            {"action": {"type": "string", "enum": ["restart", "logs"]}},
            required=["action"],
            permission="settings:write",
            handler=lambda a, ctx: ctx["dash_req"]("/api/ai-settings/n8n-action", "POST", a),
        ),
        _tool(
            "ai_settings_get",
            "ai_automation",
            "Get MCP server and n8n configuration/status.",
            {},
            read_only=True,
            permission="read",
            handler=lambda _a, ctx: ctx["dash_req"]("/api/ai-settings"),
        ),
        _tool(
            "ai_settings_rotate_mcp_token",
            "ai_automation",
            "Rotate the MCP_API_TOKEN and restart easycloud-host-mcp (admin only, destructive).",
            {},
            destructive=True,
            requires_approval=True,
            permission="settings:write",
            handler=lambda _a, ctx: ctx["dash_req"]("/api/ai-settings/rotate-mcp-token", "POST", {}),
        ),
        _tool(
            "users_list",
            "admin",
            "List dashboard users and roles (admin only).",
            {},
            read_only=True,
            permission="users:write",
            handler=lambda _a, ctx: ctx["dash_req"]("/api/users"),
        ),
        _tool(
            "users_create",
            "admin",
            "Create a new dashboard user (admin only, requires approval).",
            {
                "username": {"type": "string"},
                "display_name": {"type": "string"},
                "password": {"type": "string"},
                "role": {"type": "string", "enum": ["admin", "operator", "viewer"]},
            },
            required=["username", "password", "role"],
            requires_approval=True,
            permission="users:write",
            handler=lambda a, ctx: ctx["dash_req"]("/api/users", "POST", a),
        ),
        _tool(
            "users_disable",
            "admin",
            "Disable/delete a dashboard user by id (admin only, destructive).",
            {"user_id": {"type": "integer"}},
            required=["user_id"],
            destructive=True,
            requires_approval=True,
            permission="users:write",
            handler=lambda a, ctx: ctx["dash_req"](f"/api/users?id={int(a['user_id'])}", "DELETE"),
        ),
        _tool(
            "integrations_list",
            "admin",
            "List configured GitHub/GitLab provider integrations (admin only).",
            {},
            read_only=True,
            permission="settings:write",
            handler=lambda _a, ctx: ctx["dash_req"]("/api/integrations"),
        ),
        _tool(
            "runners_list",
            "admin",
            "List configured GitHub/GitLab action runners.",
            {},
            read_only=True,
            permission="settings:write",
            handler=lambda _a, ctx: ctx["dash_req"]("/api/runners"),
        ),
        _tool(
            "runners_dispatch",
            "admin",
            "Dispatch a configured GitHub/GitLab action runner.",
            {"runner_id": {"type": "integer"}, "inputs": {"type": "object"}},
            required=["runner_id"],
            permission="deploy",
            handler=lambda a, ctx: ctx["dash_req"]("/api/runners/dispatch", "POST", a),
        ),
        _tool(
            "audit_list",
            "admin",
            "List recent dashboard audit log events (admin only).",
            {},
            read_only=True,
            permission="users:write",
            handler=lambda _a, ctx: ctx["dash_req"]("/api/audit"),
        ),
    ]


def list_all_tools() -> list[dict[str, Any]]:
    _ensure_stores_initialized()
    specs = _static_tools()
    seen = {t["name"] for t in specs}
    for dyn in mcp_tools.list_tools():
        if dyn["name"] in seen:
            continue
        ann = dyn.get("annotations") or {}
        specs.append(
            {
                "name": dyn["name"],
                "domain": "actions",
                "description": dyn.get("description", ""),
                "inputSchema": dyn.get("inputSchema") or {"type": "object", "properties": {}},
                "annotations": {
                    "readOnlyHint": bool(ann.get("readOnlyHint", False)),
                    "destructiveHint": bool(ann.get("destructiveHint", False)),
                },
                "permission": "read" if ann.get("readOnlyHint") else "deploy",
                "requiresApproval": bool(ann.get("destructiveHint", False)),
                "handler": lambda a, _ctx, _name=dyn["name"]: mcp_tools.call_tool(_name, a),
            }
        )
    return specs


def list_tools_for_role(role: str) -> list[dict[str, Any]]:
    perms = ROLE_PERMISSIONS.get(role, ROLE_PERMISSIONS["viewer"])
    visible = []
    for t in list_all_tools():
        if t["permission"] in perms:
            visible.append(
                {
                    "name": t["name"],
                    "description": t["description"],
                    "inputSchema": t["inputSchema"],
                    "annotations": t["annotations"],
                    "x-domain": t["domain"],
                    "x-requiresApproval": t["requiresApproval"],
                }
            )
    return visible


def get_tool(name: str) -> dict[str, Any] | None:
    for t in list_all_tools():
        if t["name"] == name:
            return t
    return None


def invoke_tool(name: str, args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    tool = get_tool(name)
    if not tool:
        raise ValueError(f"Unknown tool: {name}")
    role = ctx.get("role", "viewer")
    perms = ROLE_PERMISSIONS.get(role, ROLE_PERMISSIONS["viewer"])
    if tool["permission"] not in perms:
        raise PermissionError(f"Role '{role}' lacks permission '{tool['permission']}' for tool '{name}'")
    if tool["requiresApproval"] and not ctx.get("approved", False):
        return {
            "_approvalRequired": True,
            "tool": name,
            "arguments": args,
            "message": f"Approval required before executing '{name}'",
        }
    return tool["handler"](args or {}, ctx)


def list_resources() -> list[dict[str, Any]]:
    return [
        {"uri": "easycloud://status", "name": "Server Status", "mimeType": "application/json", "description": "Live host, systemd, Docker, and k8s status"},
        {"uri": "easycloud://projects", "name": "Projects & Repos", "mimeType": "application/json", "description": "Configured projects, compose services, and GitHub repos"},
        {"uri": "easycloud://apps", "name": "Normalized Apps", "mimeType": "application/json", "description": "Normalized EasyCloud applications"},
        {"uri": "easycloud://k8s/services", "name": "Kubernetes Services", "mimeType": "application/json", "description": "Live Kubernetes pods, services, ingresses, and PVCs"},
        {"uri": "easycloud://tools", "name": "MCP Tool Catalog", "mimeType": "application/json", "description": "All registered EasyCloud MCP tools by domain"},
    ]


def read_resource(uri: str, ctx: dict[str, Any]) -> dict[str, Any]:
    _ensure_stores_initialized()
    if uri == "easycloud://status":
        data = ctx["dash_req"]("/api/status")
    elif uri == "easycloud://projects":
        data = ctx["dash_req"]("/api/projects")
    elif uri == "easycloud://apps":
        data = {"apps": apps.list_apps()}
    elif uri == "easycloud://k8s/services":
        data = app_workspace.get_live_k8s_services()
    elif uri == "easycloud://tools":
        data = {"tools": list_tools_for_role(ctx.get("role", "admin"))}
    else:
        raise ValueError(f"Unknown resource URI: {uri}")
    return {"uri": uri, "mimeType": "application/json", "data": data}


def list_prompts() -> list[dict[str, Any]]:
    return [
        {
            "name": "cluster-health-audit",
            "description": "Inspect server resources, systemd services, Docker containers, and Kubernetes cluster health.",
            "arguments": [],
        },
        {
            "name": "deploy-repo",
            "description": "Detect stack and deploy a GitHub repository to EasyCloud.",
            "arguments": [{"name": "repo", "description": "GitHub owner/repo", "required": True}],
        },
        {
            "name": "troubleshoot-service",
            "description": "Inspect logs and status for a failing compose or Kubernetes service.",
            "arguments": [{"name": "service", "description": "Service or app name", "required": True}],
        },
        {
            "name": "build-android-apk",
            "description": "Trigger an isolated Kubernetes Android APK build and check build logs.",
            "arguments": [{"name": "source_id", "description": "Git source ID", "required": True}],
        },
    ]


def get_prompt(name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    args = arguments or {}
    templates = {
        "cluster-health-audit": "Run `server_status`, `preflight_doctor`, and `k8s_list_services` to summarize host CPU/RAM/disk, failing systemd services, and Kubernetes pod readiness.",
        "deploy-repo": f"Inspect `{args.get('repo', '<owner/repo>')}` with `list_repos`, check existing apps/projects, and propose a deployment plan using `create_app` + `deploy_app` (dry_run first).",
        "troubleshoot-service": f"Inspect `{args.get('service', '<service>')}` using `k8s_list_services` / `k8s_control_service(action='logs')` or `service_action(action='logs')` and diagnose root cause.",
        "build-android-apk": f"Trigger `k8s_build_android` for source `{args.get('source_id', '<source_id>')}`, monitor job status with `k8s_list_jobs`, and inspect `k8s_get_job_logs`.",
    }
    if name not in templates:
        raise ValueError(f"Unknown prompt: {name}")
    return {
        "description": name,
        "messages": [{"role": "user", "content": {"type": "text", "text": templates[name]}}],
    }
