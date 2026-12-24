# Repository and folder automation rules

The automation module connects passive Git change events to existing WorkflowAsService definitions.

## Rule model

Each rule binds:
- one registered Git source/ref;
- one existing Mini-Cloud workflow;
- include/exclude repository-relative glob patterns;
- enabled/disabled state.

Example: include mobile/** and exclude **/build/** to trigger an Android workflow only when app source files change.

## Scheduler

Call automation.poll_all_sources() periodically from a managed systemd timer or a Kestra schedule. The function:
1. synchronizes each enabled source using Git transport;
2. skips the initial baseline;
3. checks changed paths against enabled rules;
4. invokes the linked Mini-Cloud workflow;
5. records the source event and workflow run relationship.

The module does not create unmanaged background threads. Choose a polling interval appropriate for the network and repository count.

## Force-push behavior

If the previous commit cannot be fetched, the source connector marks history_rewritten=true. Matching rules then run as full-rescan actions, even when an exact path diff is unavailable.

## Delivery notes

The first implementation invokes the workflow facade synchronously to submit/execute the workflow. For Kestra-backed workflows, the returned result contains the external execution reference. Production deployments should schedule polling with a single active leader/lock to prevent concurrent scheduler ticks across replicas.
