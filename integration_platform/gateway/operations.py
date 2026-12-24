"""SQLite persistence for asynchronous tool operations, idempotency, and audit records."""
import json
import threading
import time
import uuid
from typing import Any

from integration_platform.security.redaction import redact_secrets
from service_modules.store import connect

_CANCEL_EVENTS: dict[str, threading.Event] = {}
_CANCEL_LOCK = threading.Lock()


def initialize() -> None:
    with connect() as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS tool_operations (
          id TEXT PRIMARY KEY,
          request_id TEXT NOT NULL,
          tool_id TEXT NOT NULL,
          capability_id TEXT NOT NULL,
          actor_id TEXT NOT NULL,
          project_id TEXT NOT NULL DEFAULT '',
          status TEXT NOT NULL CHECK(status IN ('queued','running','succeeded','failed','cancelled')),
          progress INTEGER NOT NULL DEFAULT 0,
          idempotency_key TEXT NOT NULL DEFAULT '',
          input_redacted_json TEXT NOT NULL DEFAULT '{}',
          result_json TEXT,
          error_json TEXT,
          created_at INTEGER NOT NULL,
          updated_at INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_tool_operations_idempotency
          ON tool_operations(tool_id, capability_id, idempotency_key);
        CREATE TABLE IF NOT EXISTS tool_audit_events (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          request_id TEXT NOT NULL,
          actor_id TEXT NOT NULL,
          tool_id TEXT NOT NULL,
          capability_id TEXT NOT NULL,
          target TEXT NOT NULL DEFAULT '',
          outcome TEXT NOT NULL,
          metadata_json TEXT NOT NULL DEFAULT '{}',
          created_at INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_tool_audit_created
          ON tool_audit_events(created_at DESC);
        """)


def register_cancel_event(operation_id: str, event: threading.Event) -> None:
    with _CANCEL_LOCK:
        _CANCEL_EVENTS[operation_id] = event


def unregister_cancel_event(operation_id: str) -> None:
    with _CANCEL_LOCK:
        _CANCEL_EVENTS.pop(operation_id, None)


def find_by_idempotency(tool_id: str, capability_id: str, idempotency_key: str) -> dict[str, Any] | None:
    if not idempotency_key:
        return None
    with connect() as db:
        row = db.execute(
            """
            SELECT * FROM tool_operations
            WHERE tool_id=? AND capability_id=? AND idempotency_key=? AND status != 'failed'
            ORDER BY created_at DESC LIMIT 1
            """,
            (tool_id, capability_id, idempotency_key),
        ).fetchone()
    return _row_to_operation(row) if row else None


def create_operation(
    *,
    request_id: str,
    tool_id: str,
    capability_id: str,
    actor_id: str,
    project_id: str | None,
    status: str,
    idempotency_key: str | None,
    payload: dict[str, Any],
    sensitive_paths: tuple[str, ...] = (),
) -> dict[str, Any]:
    op_id = uuid.uuid4().hex
    now = int(time.time())
    redacted_input = json.dumps(redact_secrets(payload, sensitive_paths), ensure_ascii=False)
    with connect() as db:
        db.execute(
            """
            INSERT INTO tool_operations(
              id, request_id, tool_id, capability_id, actor_id, project_id,
              status, progress, idempotency_key, input_redacted_json, created_at, updated_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                op_id,
                request_id,
                tool_id,
                capability_id,
                str(actor_id),
                project_id or "",
                status,
                0 if status == "queued" else 10,
                idempotency_key or "",
                redacted_input,
                now,
                now,
            ),
        )
    return get_operation(op_id)  # type: ignore[return-value]


def update_operation(
    operation_id: str,
    *,
    status: str,
    progress: int,
    result: dict[str, Any] | None = None,
    error: dict[str, Any] | None = None,
    sensitive_paths: tuple[str, ...] = (),
) -> dict[str, Any] | None:
    now = int(time.time())
    result_json = json.dumps(redact_secrets(result, sensitive_paths), ensure_ascii=False) if result is not None else None
    error_json = json.dumps(redact_secrets(error, sensitive_paths), ensure_ascii=False) if error is not None else None
    with connect() as db:
        db.execute(
            """
            UPDATE tool_operations
            SET status=?, progress=?, result_json=?, error_json=?, updated_at=?
            WHERE id=?
            """,
            (status, progress, result_json, error_json, now, operation_id),
        )
    return get_operation(operation_id)


def get_operation(operation_id: str) -> dict[str, Any] | None:
    with connect() as db:
        row = db.execute("SELECT * FROM tool_operations WHERE id=?", (operation_id,)).fetchone()
    return _row_to_operation(row) if row else None


def cancel_operation(operation_id: str) -> dict[str, Any] | None:
    with _CANCEL_LOCK:
        event = _CANCEL_EVENTS.get(operation_id)
        if event is not None:
            event.set()
    op = get_operation(operation_id)
    if not op:
        return None
    if op["status"] in {"queued", "running"}:
        return update_operation(operation_id, status="cancelled", progress=op["progress"])
    return op


def record_audit_event(
    *,
    request_id: str,
    actor_id: str,
    tool_id: str,
    capability_id: str,
    target: str,
    outcome: str,
    metadata: dict[str, Any] | None = None,
    sensitive_paths: tuple[str, ...] = (),
) -> None:
    now = int(time.time())
    meta_json = json.dumps(redact_secrets(metadata or {}, sensitive_paths), ensure_ascii=False)
    with connect() as db:
        db.execute(
            """
            INSERT INTO tool_audit_events(request_id, actor_id, tool_id, capability_id, target, outcome, metadata_json, created_at)
            VALUES(?,?,?,?,?,?,?,?)
            """,
            (request_id, str(actor_id), tool_id, capability_id, target, outcome, meta_json, now),
        )


def list_audit_events(limit: int = 50, tool_id: str | None = None) -> list[dict[str, Any]]:
    with connect() as db:
        if tool_id:
            rows = db.execute(
                "SELECT * FROM tool_audit_events WHERE tool_id=? ORDER BY id DESC LIMIT ?",
                (tool_id, limit),
            ).fetchall()
        else:
            rows = db.execute(
                "SELECT * FROM tool_audit_events ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
    return [
        {
            "id": r["id"],
            "request_id": r["request_id"],
            "actor_id": r["actor_id"],
            "tool_id": r["tool_id"],
            "capability_id": r["capability_id"],
            "target": r["target"],
            "outcome": r["outcome"],
            "metadata": json.loads(r["metadata_json"]),
            "created_at": r["created_at"],
        }
        for r in rows
    ]


def _row_to_operation(row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "request_id": row["request_id"],
        "tool_id": row["tool_id"],
        "capability_id": row["capability_id"],
        "actor_id": row["actor_id"],
        "project_id": row["project_id"],
        "status": row["status"],
        "progress": row["progress"],
        "idempotency_key": row["idempotency_key"],
        "input": json.loads(row["input_redacted_json"]),
        "result": json.loads(row["result_json"]) if row["result_json"] else None,
        "error": json.loads(row["error_json"]) if row["error_json"] else None,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }
