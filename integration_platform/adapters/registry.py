"""Adapter registration and semantic version compatibility checks."""
import re
from typing import Iterable

from .base import AdapterError, ToolAdapter

_SEMVER_RE = re.compile(r"^(\d+)(?:\.(\d+))?(?:\.(\d+))?$")


def _parse_version(version: str) -> tuple[int, int, int]:
    match = _SEMVER_RE.fullmatch((version or "").strip())
    if not match:
        raise AdapterError("VALIDATION_ERROR", f"Invalid adapter version: {version!r}")
    return (
        int(match.group(1)),
        int(match.group(2) or 0),
        int(match.group(3) or 0),
    )


def is_compatible(required_version: str | None, actual_version: str) -> bool:
    """Major-version compatibility check: actual >= required within the same major version."""
    if not required_version:
        return True
    req = _parse_version(required_version)
    act = _parse_version(actual_version)
    return act[0] == req[0] and act >= req


class AdapterRegistry:
    """In-memory registry for ToolAdapter instances."""

    def __init__(self):
        self._adapters: dict[str, ToolAdapter] = {}

    def register(self, adapter: ToolAdapter, *, overwrite: bool = False) -> ToolAdapter:
        if not isinstance(adapter, ToolAdapter):
            raise AdapterError("VALIDATION_ERROR", "adapter must implement ToolAdapter")
        if not adapter.adapter_id or not isinstance(adapter.adapter_id, str):
            raise AdapterError("VALIDATION_ERROR", "adapter.adapter_id must be a non-empty string")
        _parse_version(adapter.version)
        if adapter.adapter_id in self._adapters and not overwrite:
            raise AdapterError("VALIDATION_ERROR", f"Adapter '{adapter.adapter_id}' is already registered")
        self._adapters[adapter.adapter_id] = adapter
        return adapter

    def unregister(self, adapter_id: str) -> bool:
        return self._adapters.pop(adapter_id, None) is not None

    def get(self, adapter_id: str, *, required_version: str | None = None) -> ToolAdapter:
        adapter = self._adapters.get(adapter_id)
        if adapter is None:
            raise AdapterError("NOT_FOUND", f"Adapter '{adapter_id}' is not registered")
        if not is_compatible(required_version, adapter.version):
            raise AdapterError(
                "VALIDATION_ERROR",
                f"Adapter '{adapter_id}' version {adapter.version} is incompatible with required {required_version}",
            )
        return adapter

    def list_adapters(self) -> list[dict]:
        return [
            {
                "id": a.adapter_id,
                "version": a.version,
                "transports": list(a.supported_transports),
            }
            for a in self._adapters.values()
        ]

    def clear(self) -> None:
        self._adapters.clear()


adapter_registry = AdapterRegistry()
