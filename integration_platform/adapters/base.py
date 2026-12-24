"""Provider-neutral Tool Adapter contracts, envelopes, and extension points."""
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field
import threading
import time
from typing import Any, Iterator

from integration_platform.security.redaction import redact_secrets

ADAPTER_ERROR_CODES = frozenset({
    "VALIDATION_ERROR",
    "UNAUTHORIZED",
    "FORBIDDEN",
    "NOT_FOUND",
    "TIMEOUT",
    "CANCELLED",
    "DESTINATION_BLOCKED",
    "RATE_LIMITED",
    "UNSUPPORTED_OPERATION",
    "UPSTREAM_ERROR",
    "INTERNAL_ERROR",
})


class AdapterError(Exception):
    """Normalized adapter exception with stable error code and redacted details."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        safe_details: dict[str, Any] | None = None,
        retryable: bool = False,
    ):
        if code not in ADAPTER_ERROR_CODES:
            code = "INTERNAL_ERROR"
        super().__init__(message)
        self.code = code
        self.message = message
        self.safe_details = redact_secrets(safe_details or {})
        self.retryable = retryable

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": redact_secrets(self.message),
            "retryable": self.retryable,
            "details": self.safe_details,
        }


@dataclass(frozen=True)
class OperationContext:
    request_id: str
    actor_id: str
    actor_role: str = "viewer"
    project_id: str | None = None
    credential_ref: str | None = None
    timeout_seconds: float = 15.0
    cancel_event: threading.Event | None = None
    diagnostic_mode: bool = False
    allowed_hosts: tuple[str, ...] = ()
    sensitive_paths: tuple[str, ...] = ()

    def is_cancelled(self) -> bool:
        return bool(self.cancel_event is not None and self.cancel_event.is_set())

    def check_cancelled(self) -> None:
        if self.is_cancelled():
            raise AdapterError("CANCELLED", "Operation was cancelled")


@dataclass
class ValidationResult:
    valid: bool
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    timestamp: int = field(default_factory=lambda: int(time.time()))

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class HealthResult:
    status: str  # healthy | degraded | unavailable
    message: str = ""
    latency_ms: float | None = None
    provider_meta: dict[str, Any] = field(default_factory=dict)
    timestamp: int = field(default_factory=lambda: int(time.time()))

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["provider_meta"] = redact_secrets(payload["provider_meta"])
        return payload


@dataclass
class PaginationInfo:
    next_cursor: str | None = None
    has_more: bool = False
    total: int | None = None


@dataclass
class OperationResult:
    ok: bool
    data: Any = None
    error: dict[str, Any] | None = None
    pagination: PaginationInfo | None = None
    provider_meta: dict[str, Any] = field(default_factory=dict)
    raw_response: Any = None
    timestamp: int = field(default_factory=lambda: int(time.time()))

    def to_dict(self, *, diagnostic_mode: bool = False, sensitive_paths: tuple[str, ...] = ()) -> dict[str, Any]:
        out: dict[str, Any] = {
            "ok": self.ok,
            "data": redact_secrets(self.data, sensitive_paths),
            "error": redact_secrets(self.error, sensitive_paths) if self.error else None,
            "pagination": asdict(self.pagination) if self.pagination else None,
            "provider_meta": redact_secrets(self.provider_meta, sensitive_paths),
            "timestamp": self.timestamp,
        }
        if diagnostic_mode and self.raw_response is not None:
            out["raw_response"] = redact_secrets(self.raw_response, sensitive_paths)
        return out


@dataclass
class ToolEvent:
    event_id: str
    tool_id: str
    event_type: str
    payload: dict[str, Any] = field(default_factory=dict)
    timestamp: int = field(default_factory=lambda: int(time.time()))

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "tool_id": self.tool_id,
            "event_type": self.event_type,
            "payload": redact_secrets(self.payload),
            "timestamp": self.timestamp,
        }


class ToolAdapter(ABC):
    """Provider-neutral contract implemented by all Mini-Cloud tool adapters."""

    adapter_id: str = ""
    version: str = "1.0.0"
    supported_transports: tuple[str, ...] = ("rest",)

    @abstractmethod
    def validate_config(self, config: dict[str, Any]) -> ValidationResult:
        """Validate adapter-specific configuration without performing network calls."""

    @abstractmethod
    def discover_capabilities(self, ctx: OperationContext) -> list[dict[str, Any]]:
        """Return capability descriptors supported by this adapter."""

    @abstractmethod
    def health_check(self, ctx: OperationContext) -> HealthResult:
        """Check upstream tool availability."""

    @abstractmethod
    def execute(self, operation: str, payload: dict[str, Any], ctx: OperationContext) -> OperationResult:
        """Execute an allowlisted capability operation."""

    def get_resource(self, resource_type: str, resource_id: str, ctx: OperationContext) -> OperationResult:
        raise AdapterError(
            "UNSUPPORTED_OPERATION",
            f"Adapter '{self.adapter_id}' does not implement get_resource",
        )

    def subscribe_events(self, ctx: OperationContext) -> Iterator[ToolEvent]:
        raise AdapterError(
            "UNSUPPORTED_OPERATION",
            f"Adapter '{self.adapter_id}' does not implement subscribe_events",
        )


# Extension points for future transport adapters (Issue #28)
class GraphQLAdapter(ToolAdapter, ABC):
    supported_transports = ("graphql",)


class GrpcAdapter(ToolAdapter, ABC):
    supported_transports = ("grpc",)


class KubernetesAdapter(ToolAdapter, ABC):
    supported_transports = ("kubernetes",)


class McpAdapter(ToolAdapter, ABC):
    supported_transports = ("mcp",)
