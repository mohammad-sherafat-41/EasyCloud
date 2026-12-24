"""Server-side Integration Gateway enforcing RBAC, credentials, SSRF policy, and audit."""
import threading
import uuid
from typing import Any
from urllib.parse import urlparse

from integration_platform import registry as tool_registry
from integration_platform.adapters import AdapterError, OperationContext, adapter_registry
from integration_platform.gateway.credentials import CredentialResolver
from integration_platform.gateway.operations import (
    cancel_operation as db_cancel_operation,
    create_operation,
    find_by_idempotency,
    get_operation as db_get_operation,
    initialize as initialize_operations,
    list_audit_events,
    record_audit_event,
    register_cancel_event,
    unregister_cancel_event,
    update_operation,
)
from integration_platform.gateway.policy import PolicyError, SlidingWindowRateLimiter, authorize_capability


class IntegrationGateway:
    """Single server-side entry point for invoking registered tool capabilities."""

    def __init__(
        self,
        *,
        adapters=None,
        credentials: CredentialResolver | None = None,
        rate_limiter: SlidingWindowRateLimiter | None = None,
    ):
        self.adapters = adapters or adapter_registry
        self.credentials = credentials or CredentialResolver()
        self.rate_limiter = rate_limiter or SlidingWindowRateLimiter()
        initialize_operations()

    def _resolve_tool(self, tool_id: str) -> dict[str, Any]:
        tool = tool_registry.get(tool_id)
        if not tool:
            raise AdapterError("NOT_FOUND", f"Tool '{tool_id}' is not registered")
        if tool.get("lifecycle_state") == "disabled":
            raise AdapterError("FORBIDDEN", f"Tool '{tool_id}' is disabled")
        return tool

    def _resolve_capability(self, tool: dict[str, Any], capability_id: str) -> dict[str, Any]:
        for cap in tool.get("manifest", {}).get("capabilities", []):
            if cap.get("id") == capability_id:
                return cap
        raise AdapterError("NOT_FOUND", f"Capability '{capability_id}' not found on tool '{tool['id']}'")

    def _allowed_hosts_for_tool(self, tool: dict[str, Any]) -> tuple[str, ...]:
        manifest = tool.get("manifest", {})
        hosts = []
        for url in (manifest.get("endpoints") or {}).values():
            host = urlparse(url).hostname
            if host:
                hosts.append(host.lower())
        for host in manifest.get("allowedHosts") or []:
            if host:
                hosts.append(str(host).lower())
        return tuple(dict.fromkeys(hosts))

    def _build_context(
        self,
        tool: dict[str, Any],
        *,
        actor: dict[str, Any],
        request_id: str,
        project_id: str | None = None,
        timeout_seconds: float = 15.0,
        cancel_event: threading.Event | None = None,
        diagnostic_mode: bool = False,
    ) -> OperationContext:
        manifest = tool.get("manifest", {})
        sensitive_paths = tuple(manifest.get("sensitivePaths") or ())
        return OperationContext(
            request_id=request_id,
            actor_id=str(actor.get("username") or actor.get("id") or "anonymous"),
            actor_role=str(actor.get("role", "viewer")),
            project_id=project_id,
            credential_ref=manifest.get("credentialRef"),
            timeout_seconds=timeout_seconds,
            cancel_event=cancel_event,
            diagnostic_mode=diagnostic_mode,
            allowed_hosts=self._allowed_hosts_for_tool(tool),
            sensitive_paths=sensitive_paths,
        )

    def invoke(
        self,
        tool_id: str,
        capability_id: str,
        payload: dict[str, Any] | None = None,
        *,
        actor: dict[str, Any] | None,
        project_id: str | None = None,
        idempotency_key: str | None = None,
        approval_granted: bool = False,
        async_mode: bool = False,
        diagnostic_mode: bool = False,
        timeout_seconds: float = 15.0,
    ) -> dict[str, Any]:
        request_id = uuid.uuid4().hex
        actor_id = str((actor or {}).get("username") or (actor or {}).get("id") or "anonymous")
        body = payload if isinstance(payload, dict) else {}

        try:
            tool = self._resolve_tool(tool_id)
            cap = self._resolve_capability(tool, capability_id)
            authorize_capability(actor, cap, project_id=project_id, approval_granted=approval_granted)
            self.rate_limiter.check(actor_id, tool_id)
        except AdapterError as exc:
            record_audit_event(
                request_id=request_id,
                actor_id=actor_id,
                tool_id=tool_id,
                capability_id=capability_id,
                target=project_id or tool_id,
                outcome="denied" if exc.code in {"UNAUTHORIZED", "FORBIDDEN", "RATE_LIMITED"} else "error",
                metadata={"error": exc.to_dict()},
            )
            raise

        if cap.get("operation") in {"write", "destructive"} and idempotency_key:
            existing = find_by_idempotency(tool_id, capability_id, idempotency_key)
            if existing is not None:
                return existing

        adapter_spec = tool.get("manifest", {}).get("adapter") or {}
        adapter = self.adapters.get(
            adapter_spec.get("id", ""),
            required_version=adapter_spec.get("version"),
        )
        sensitive_paths = tuple(tool.get("manifest", {}).get("sensitivePaths") or ())
        cancel_event = threading.Event()

        op_record = create_operation(
            request_id=request_id,
            tool_id=tool_id,
            capability_id=capability_id,
            actor_id=actor_id,
            project_id=project_id,
            status="queued" if async_mode else "running",
            idempotency_key=idempotency_key,
            payload=body,
            sensitive_paths=sensitive_paths,
        )
        op_id = op_record["id"]
        register_cancel_event(op_id, cancel_event)

        ctx = self._build_context(
            tool,
            actor=actor or {},
            request_id=request_id,
            project_id=project_id,
            timeout_seconds=timeout_seconds,
            cancel_event=cancel_event,
            diagnostic_mode=diagnostic_mode,
        )

        def _run() -> dict[str, Any]:
            try:
                if async_mode:
                    update_operation(op_id, status="running", progress=25, sensitive_paths=sensitive_paths)
                result = adapter.execute(capability_id, body, ctx)
                result_dict = result.to_dict(diagnostic_mode=diagnostic_mode, sensitive_paths=sensitive_paths)
                updated = update_operation(
                    op_id,
                    status="succeeded",
                    progress=100,
                    result=result_dict,
                    sensitive_paths=sensitive_paths,
                )
                record_audit_event(
                    request_id=request_id,
                    actor_id=actor_id,
                    tool_id=tool_id,
                    capability_id=capability_id,
                    target=project_id or tool_id,
                    outcome="succeeded",
                    metadata={"operation_id": op_id},
                    sensitive_paths=sensitive_paths,
                )
                return updated  # type: ignore[return-value]
            except AdapterError as exc:
                status = "cancelled" if exc.code == "CANCELLED" else "failed"
                err_dict = exc.to_dict()
                updated = update_operation(
                    op_id,
                    status=status,
                    progress=100,
                    error=err_dict,
                    sensitive_paths=sensitive_paths,
                )
                record_audit_event(
                    request_id=request_id,
                    actor_id=actor_id,
                    tool_id=tool_id,
                    capability_id=capability_id,
                    target=project_id or tool_id,
                    outcome=status,
                    metadata={"operation_id": op_id, "error": err_dict},
                    sensitive_paths=sensitive_paths,
                )
                if not async_mode:
                    raise
                return updated  # type: ignore[return-value]
            except Exception as exc:
                err_dict = AdapterError("INTERNAL_ERROR", str(exc)).to_dict()
                updated = update_operation(
                    op_id,
                    status="failed",
                    progress=100,
                    error=err_dict,
                    sensitive_paths=sensitive_paths,
                )
                record_audit_event(
                    request_id=request_id,
                    actor_id=actor_id,
                    tool_id=tool_id,
                    capability_id=capability_id,
                    target=project_id or tool_id,
                    outcome="failed",
                    metadata={"operation_id": op_id, "error": err_dict},
                    sensitive_paths=sensitive_paths,
                )
                if not async_mode:
                    raise AdapterError("INTERNAL_ERROR", str(exc)) from exc
                return updated  # type: ignore[return-value]
            finally:
                unregister_cancel_event(op_id)

        if async_mode:
            thread = threading.Thread(target=_run, daemon=True)
            thread.start()
            return op_record
        return _run()

    def test_connection(self, tool_id: str, *, actor: dict[str, Any] | None) -> dict[str, Any]:
        request_id = uuid.uuid4().hex
        actor_id = str((actor or {}).get("username") or (actor or {}).get("id") or "anonymous")
        tool = self._resolve_tool(tool_id)
        authorize_capability(actor, {"id": "connections.test", "operation": "read", "permission": "tools.read"})
        adapter_spec = tool.get("manifest", {}).get("adapter") or {}
        adapter = self.adapters.get(adapter_spec.get("id", ""), required_version=adapter_spec.get("version"))
        ctx = self._build_context(tool, actor=actor or {}, request_id=request_id)
        health = adapter.health_check(ctx)
        if health.status in {"healthy", "degraded", "unavailable"}:
            tool_registry.set_state(tool_id, health.status)
        record_audit_event(
            request_id=request_id,
            actor_id=actor_id,
            tool_id=tool_id,
            capability_id="connections.test",
            target=tool_id,
            outcome=health.status,
            metadata=health.to_dict(),
        )
        return health.to_dict()

    def get_operation(self, operation_id: str, *, actor: dict[str, Any] | None) -> dict[str, Any]:
        authorize_capability(actor, {"id": "operations.read", "operation": "read", "permission": "tools.read"})
        op = db_get_operation(operation_id)
        if not op:
            raise AdapterError("NOT_FOUND", f"Operation '{operation_id}' not found")
        return op

    def cancel_operation(self, operation_id: str, *, actor: dict[str, Any] | None) -> dict[str, Any]:
        authorize_capability(actor, {"id": "operations.cancel", "operation": "write", "permission": "tools.write"})
        op = db_cancel_operation(operation_id)
        if not op:
            raise AdapterError("NOT_FOUND", f"Operation '{operation_id}' not found")
        record_audit_event(
            request_id=op["request_id"],
            actor_id=str((actor or {}).get("username") or (actor or {}).get("id") or "anonymous"),
            tool_id=op["tool_id"],
            capability_id=op["capability_id"],
            target=op["id"],
            outcome="cancelled",
            metadata={"operation_id": op["id"]},
        )
        return op

    def list_audit(self, *, actor: dict[str, Any] | None, limit: int = 50, tool_id: str | None = None) -> list[dict[str, Any]]:
        authorize_capability(actor, {"id": "audit.read", "operation": "read", "permission": "tools.read"})
        return list_audit_events(limit=limit, tool_id=tool_id)
