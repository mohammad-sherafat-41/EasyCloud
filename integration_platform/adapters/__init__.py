"""Provider-neutral Tool Adapter SDK and registry."""
from .base import (
    ADAPTER_ERROR_CODES,
    AdapterError,
    GraphQLAdapter,
    GrpcAdapter,
    HealthResult,
    KubernetesAdapter,
    McpAdapter,
    OperationContext,
    OperationResult,
    PaginationInfo,
    ToolAdapter,
    ToolEvent,
    ValidationResult,
)
from .mock import MockToolAdapter
from .registry import AdapterRegistry, adapter_registry, is_compatible
from .rest import RestOpenApiAdapter

__all__ = [
    "ADAPTER_ERROR_CODES",
    "AdapterError",
    "AdapterRegistry",
    "GraphQLAdapter",
    "GrpcAdapter",
    "HealthResult",
    "KubernetesAdapter",
    "McpAdapter",
    "MockToolAdapter",
    "OperationContext",
    "OperationResult",
    "PaginationInfo",
    "RestOpenApiAdapter",
    "ToolAdapter",
    "ToolEvent",
    "ValidationResult",
    "adapter_registry",
    "is_compatible",
]
