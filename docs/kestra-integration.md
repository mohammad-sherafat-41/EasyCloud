# Kestra Workflow Engine Adapter

Mini-Cloud keeps WorkflowAsService as its stable control-plane API and delegates durable orchestration to Kestra. The adapter does not implement a second scheduler or DAG engine.

## Configuration

Set these variables in the dashboard/Mini-Cloud service environment:

- KESTRA_URL: internal Kestra base URL, for example http://kestra:8080.
- KESTRA_TENANT: API tenant, default main (Kestra OSS API uses main).
- KESTRA_USERNAME and KESTRA_PASSWORD: optional Basic Auth credentials.
- KESTRA_API_TOKEN: optional Bearer token; takes precedence over Basic Auth.

Do not place credentials in the URL or workflow definitions. Use the deployment's secret manager / Kubernetes Secret references.

## Adapter operations

The service_modules.kestra module provides:
- health()
- create_flow(yaml_source)
- trigger(namespace, flow_id, inputs)
- get_execution(execution_id)
- list_executions(namespace, flow_id, size)
- cancel_execution(execution_id)

Execution creation uses Kestra's native POST /api/v1/{tenant}/executions/{namespace}/{flowId} endpoint and multipart form inputs. Execution state is retrieved by ID. Cancellation uses the execution kill action.

## Responsibility boundaries

- Mini-Cloud: users, RBAC, projects, source definitions, workflow facade, audit trail and normalized run references.
- Kestra: flow definitions and durable execution scheduling/state.
- Kubernetes: isolated execution workloads and long-running services.
- n8n: general app integration and AI automation already present in this repository.

## API references

- https://kestra.io/docs/how-to-guides/api
- https://kestra.io/docs/workflow-components/execution

This adapter is a client integration only; deploying and configuring a Kestra server is a separate infrastructure step.
