# Integration Manifest and Tool Registry

The Tool Registry is implemented in `integration_platform/registry.py` and uses the existing `SERVICE_MODULES_DB_PATH` SQLite metadata database through `service_modules.store.connect()`.

## Register a tool

```python
from integration_platform import registry

registry.initialize()
tool = registry.register({
    "schemaVersion": "1.0",
    "id": "github-actions",
    "name": "GitHub Actions",
    "category": "ci-cd",
    "integrationMode": "api",
    "adapter": {"id": "github", "version": "1.0"},
    "capabilities": [
        {
            "id": "workflows.list",
            "operation": "read",
            "permission": "workflows.read",
            "inputSchema": {"type": "object"}
        }
    ]
})
```

## Lifecycle and lookup

- `registry.get(tool_id)`: fetch one registered tool and parsed manifest.
- `registry.list_tools(category=None, state=None)`: list tools, optionally filtered.
- `registry.list_capabilities(tool_id)`: list declared capabilities.
- `registry.set_state(tool_id, state)`: update lifecycle state.
- `registry.remove(tool_id)`: remove registry metadata only. It never uninstalls an upstream service.

Registering the same tool ID updates its manifest but preserves its lifecycle state and original creation timestamp.

## Manifest rules

- Schema version is currently `1.0`.
- Tool IDs and capability IDs are stable lowercase identifiers.
- Integration modes: `api`, `api_ui`, `proxy`, `cli`.
- Capability operation classes: `read`, `write`, `destructive`.
- API/CLI modes require an adapter ID.
- Endpoint URLs must be absolute HTTP(S) URLs without embedded username/password.
- Credentials are represented only by opaque `credentialRef` values. Never include secret material in manifests.

The JSON Schema is at `schemas/tool-integration-manifest.schema.json`. Runtime validation is currently implemented with Python standard-library checks; full JSON Schema validation and adapter-specific config validation are follow-up work.

## Security boundary

The registry is metadata storage, not an execution gateway. Do not invoke provider operations directly from registry functions. All execution must be routed through the future Integration Gateway, which will enforce user permissions, destination policy, secret resolution, timeouts and audit.

## Tests

```bash
python -m unittest discover -s tests -v
```
