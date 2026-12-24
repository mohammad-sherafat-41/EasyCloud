"""WorkflowAsService facade for local actions and external Kestra flows."""
import re
import uuid

from .store import connect, initialize as initialize_store, encode, decode
from . import actions, kestra


def initialize():
    initialize_store()


def register(name, definition):
    steps = definition.get("steps")
    if not isinstance(steps, list) or not steps:
        raise ValueError("Workflow requires a non-empty steps array")
    if len(steps) > 50:
        raise ValueError("A workflow may contain at most 50 steps")
    seen = set()
    for step in steps:
        sid = step.get("id")
        aid = step.get("action_id")
        if not sid or sid in seen or not aid:
            raise ValueError("Each step needs a unique id and action_id")
        if not actions.get(aid):
            raise ValueError(f"Unknown action: {aid}")
        seen.add(sid)
    wid = str(uuid.uuid4())
    with connect() as db:
        db.execute(
            "INSERT INTO workflows(id,name,definition_json) VALUES(?,?,?)",
            (wid, name, encode(definition)),
        )
    return {"id": wid, "name": name, "steps": len(steps), "engine": "local", "enabled": True}


def register_kestra(name, namespace, flow_id):
    """Register a Kestra flow reference without copying its definition."""
    name = str(name or "").strip()
    if not name or len(name) > 120:
        raise ValueError("Workflow name must contain 1 to 120 characters")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", str(namespace or "")):
        raise ValueError("Invalid Kestra namespace")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", str(flow_id or "")):
        raise ValueError("Invalid Kestra flow id")
    wid = str(uuid.uuid4())
    definition = {"engine": "kestra", "namespace": namespace, "flow_id": flow_id}
    with connect() as db:
        db.execute(
            "INSERT INTO workflows(id,name,definition_json) VALUES(?,?,?)",
            (wid, name, encode(definition)),
        )
    return {"id": wid, "name": name, "engine": "kestra", "namespace": namespace,
            "flow_id": flow_id, "enabled": True}


def list_workflows():
    with connect() as db:
        rows = db.execute(
            "SELECT id,name,enabled,definition_json,created_at,updated_at "
            "FROM workflows ORDER BY created_at DESC"
        ).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        definition = decode(item.pop("definition_json"))
        item["engine"] = definition.get("engine", "local")
        if item["engine"] == "kestra":
            item["namespace"] = definition.get("namespace")
            item["flow_id"] = definition.get("flow_id")
        result.append(item)
    return result


def _resolve(value, context):
    if isinstance(value, dict) and set(value) == {"$step", "path"}:
        current = context.get(value["$step"])
        for part in value["path"].split(".") if value["path"] else []:
            current = current[part] if isinstance(current, dict) else current[int(part)]
        return current
    if isinstance(value, dict):
        return {key: _resolve(item, context) for key, item in value.items()}
    if isinstance(value, list):
        return [_resolve(item, context) for item in value]
    return value


def _kestra_status(execution):
    state = execution.get("state", {})
    current = state.get("current", "") if isinstance(state, dict) else str(state)
    return {
        "CREATED": "queued", "QUEUED": "queued", "RUNNING": "running",
        "SUCCESS": "succeeded", "FAILED": "failed", "KILLED": "cancelled",
        "WARNING": "warning", "PAUSED": "paused",
    }.get(str(current).upper(), "unknown")


def run(workflow_id, inputs=None):
    with connect() as db:
        row = db.execute(
            "SELECT * FROM workflows WHERE id=? AND enabled=1", (workflow_id,)
        ).fetchone()
    if not row:
        raise ValueError("Workflow not found or disabled")
    run_id = str(uuid.uuid4())
    definition = decode(row["definition_json"])
    if definition.get("engine") == "kestra":
        with connect() as db:
            db.execute(
                "INSERT INTO workflow_runs(id,workflow_id,status) VALUES(?,?,'submitting')",
                (run_id, workflow_id),
            )
        try:
            execution = kestra.trigger(
                definition["namespace"], definition["flow_id"], inputs or {}
            )
            external_id = execution.get("id")
            if not external_id:
                raise RuntimeError("Kestra did not return an execution ID")
            status = _kestra_status(execution)
            result = {
                "run_id": run_id, "workflow_id": workflow_id, "engine": "kestra",
                "external_execution_id": external_id, "status": status,
                "execution": execution,
            }
            with connect() as db:
                db.execute(
                    "UPDATE workflow_runs SET status=?,result_json=?,"
                    "finished_at=CASE WHEN ? IN ('succeeded','failed','cancelled') "
                    "THEN CURRENT_TIMESTAMP ELSE finished_at END WHERE id=?",
                    (status, encode(result), status, run_id),
                )
            return result
        except Exception as exc:
            with connect() as db:
                db.execute(
                    "UPDATE workflow_runs SET status='failed',error=?,finished_at=CURRENT_TIMESTAMP "
                    "WHERE id=?", (str(exc)[:2000], run_id),
                )
            raise

    context = {"input": inputs or {}}
    step_results = []
    with connect() as db:
        db.execute(
            "INSERT INTO workflow_runs(id,workflow_id,status) VALUES(?,?,'running')",
            (run_id, workflow_id),
        )
    try:
        for step in definition["steps"]:
            payload = _resolve(
                step.get("inputs", {"$step": "input", "path": ""}), context
            )
            result = actions.invoke(step["action_id"], payload)
            context[step["id"]] = result
            step_results.append({
                "step_id": step["id"], "status": "succeeded", "result": result
            })
        result = {
            "run_id": run_id, "workflow_id": workflow_id, "status": "succeeded",
            "steps": step_results,
            "outputs": _resolve(definition.get("outputs", {}), context),
        }
        with connect() as db:
            db.execute(
                "UPDATE workflow_runs SET status='succeeded',result_json=?,"
                "finished_at=CURRENT_TIMESTAMP WHERE id=?",
                (encode(result), run_id),
            )
        return result
    except Exception as exc:
        result = {
            "run_id": run_id, "workflow_id": workflow_id, "status": "failed",
            "steps": step_results, "error": str(exc),
        }
        with connect() as db:
            db.execute(
                "UPDATE workflow_runs SET status='failed',result_json=?,error=?,"
                "finished_at=CURRENT_TIMESTAMP WHERE id=?",
                (encode(result), str(exc)[:2000], run_id),
            )
        raise


def _run_record(run_id):
    with connect() as db:
        row = db.execute("SELECT * FROM workflow_runs WHERE id=?", (run_id,)).fetchone()
    if not row:
        raise ValueError("Workflow run not found")
    return dict(row)


def refresh_run(run_id):
    """Refresh a Kestra-backed run and persist its latest normalized state."""
    row = _run_record(run_id)
    result = decode(row["result_json"])
    if result.get("engine") != "kestra" or not result.get("external_execution_id"):
        return result
    execution = kestra.get_execution(result["external_execution_id"])
    status = _kestra_status(execution)
    result["execution"] = execution
    result["status"] = status
    with connect() as db:
        db.execute(
            "UPDATE workflow_runs SET status=?,result_json=?,"
            "finished_at=CASE WHEN ? IN ('succeeded','failed','cancelled') "
            "THEN COALESCE(finished_at,CURRENT_TIMESTAMP) ELSE finished_at END WHERE id=?",
            (status, encode(result), status, run_id),
        )
    return result


def cancel_run(run_id):
    row = _run_record(run_id)
    result = decode(row["result_json"])
    if result.get("engine") != "kestra" or not result.get("external_execution_id"):
        raise ValueError("Only Kestra-backed runs can be cancelled through this adapter")
    response = kestra.cancel_execution(result["external_execution_id"])
    result["cancel_response"] = response
    result["status"] = "cancelling"
    with connect() as db:
        db.execute(
            "UPDATE workflow_runs SET status='cancelling',result_json=? WHERE id=?",
            (encode(result), run_id),
        )
    return result
