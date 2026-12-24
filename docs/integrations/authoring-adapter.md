# Authoring a Mini-Cloud Tool Adapter

All provider integrations implement `ToolAdapter` from `integration_platform.adapters.base` so the dashboard and Integration Gateway remain provider-neutral.

## Required Contract

Subclass `ToolAdapter` (or a transport base such as `RestOpenApiAdapter`, `GraphQLAdapter`, `GrpcAdapter`, `KubernetesAdapter`, or `McpAdapter`):

- `adapter_id`: unique lowercase identifier (for example `"github"`, `"rest-openapi"`).
- `version`: semantic version string (for example `"1.0.0"`).
- `validate_config(config) -> ValidationResult`: offline validation of configuration.
- `discover_capabilities(ctx) -> list[dict]`: capability descriptors matching `schemas/tool-integration-manifest.schema.json`.
- `health_check(ctx) -> HealthResult`: returns `healthy`, `degraded`, or `unavailable`.
- `execute(operation, payload, ctx) -> OperationResult`: executes an allowlisted operation.

## Security Rules

1. Never accept raw secrets in adapter configs; resolve credentials via `ctx.credential_ref` inside the Integration Gateway.
2. Always route HTTP requests through `integration_platform.security.outbound.safe_http_request` with explicit `allowed_hosts`.
3. Never spawn host shells (`shell=True`) from an adapter.
4. Check `ctx.check_cancelled()` before and during long operations.
5. Raise `AdapterError` with a stable code from `ADAPTER_ERROR_CODES`. Sensitive fields are automatically redacted by `OperationResult.to_dict()` and `AdapterError.to_dict()`.

## Contract Tests

Run the adapter contract suite:

```bash
python3 -m unittest tests/test_adapter_contracts.py -v
```
