"""Mock ToolAdapter for contract testing and local development."""
import time
from typing import Any

from .base import (
    AdapterError,
    HealthResult,
    OperationContext,
    OperationResult,
    PaginationInfo,
    ToolAdapter,
    ValidationResult,
)


class MockToolAdapter(ToolAdapter):
    adapter_id = "mock"
    version = "1.0.0"
    supported_transports = ("mock",)

    def __init__(self, *, items: list[dict[str, Any]] | None = None):
        self.items = items if items is not None else [{"id": f"item-{i}"} for i in range(1, 6)]
        self.calls: list[dict[str, Any]] = []

    def validate_config(self, config: dict[str, Any]) -> ValidationResult:
        errors = []
        if not isinstance(config, dict):
            errors.append("config must be an object")
        elif config.get("fail_validation"):
            errors.append("Simulated validation failure")
        return ValidationResult(valid=len(errors) == 0, errors=errors)

    def discover_capabilities(self, ctx: OperationContext) -> list[dict[str, Any]]:
        ctx.check_cancelled()
        return [
            {"id": "items.list", "operation": "read", "permission": "mock.read", "inputSchema": {"type": "object"}},
            {"id": "items.create", "operation": "write", "permission": "mock.write", "inputSchema": {"type": "object"}},
            {"id": "items.delete", "operation": "destructive", "permission": "mock.delete", "inputSchema": {"type": "object"}},
        ]

    def health_check(self, ctx: OperationContext) -> HealthResult:
        ctx.check_cancelled()
        return HealthResult(status="healthy", message="mock ok", latency_ms=0.5, provider_meta={"actor_id": ctx.actor_id})

    def execute(self, operation: str, payload: dict[str, Any], ctx: OperationContext) -> OperationResult:
        ctx.check_cancelled()
        self.calls.append({
            "operation": operation,
            "request_id": ctx.request_id,
            "actor_id": ctx.actor_id,
            "project_id": ctx.project_id,
            "credential_ref": ctx.credential_ref,
        })

        delay = float(payload.get("sleep_seconds", 0)) if isinstance(payload, dict) else 0.0
        if delay > 0:
            if delay > ctx.timeout_seconds:
                raise AdapterError("TIMEOUT", "Mock operation exceeded timeout", retryable=True)
            step = 0.02
            elapsed = 0.0
            while elapsed < delay:
                ctx.check_cancelled()
                time.sleep(min(step, delay - elapsed))
                elapsed += step
            ctx.check_cancelled()

        if isinstance(payload, dict) and payload.get("force_error"):
            raise AdapterError(str(payload["force_error"]), "Simulated adapter error", safe_details={"token": "leaked-secret"})

        if operation == "items.list":
            limit = int(payload.get("limit", 2))
            offset = int(payload.get("cursor") or 0)
            page = self.items[offset : offset + limit]
            next_offset = offset + limit
            has_more = next_offset < len(self.items)
            return OperationResult(
                ok=True,
                data={"items": page, "actor_id": ctx.actor_id, "request_id": ctx.request_id},
                pagination=PaginationInfo(
                    next_cursor=str(next_offset) if has_more else None,
                    has_more=has_more,
                    total=len(self.items),
                ),
                provider_meta={"adapter": self.adapter_id},
                raw_response={"secret_token": "raw-secret-123", "items": page} if ctx.diagnostic_mode else None,
            )

        if operation in {"items.create", "items.delete", "echo"}:
            return OperationResult(
                ok=True,
                data={"operation": operation, "payload": payload, "actor_id": ctx.actor_id},
                provider_meta={"request_id": ctx.request_id},
                raw_response={"Authorization": "Bearer supersecret"} if ctx.diagnostic_mode else None,
            )

        raise AdapterError("UNSUPPORTED_OPERATION", f"Unknown operation: {operation}")
