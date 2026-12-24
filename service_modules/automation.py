"""Repository/folder automation rules connecting passive Git events to workflows."""
import json
import uuid

from .store import connect
from . import git_sources, workflows


def initialize():
    git_sources.initialize()
    workflows.initialize()
    with connect() as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS repository_automation_rules (
          id TEXT PRIMARY KEY,
          source_id TEXT NOT NULL REFERENCES git_sources(id) ON DELETE CASCADE,
          name TEXT NOT NULL,
          workflow_id TEXT NOT NULL REFERENCES workflows(id),
          include_json TEXT NOT NULL DEFAULT '["**"]',
          exclude_json TEXT NOT NULL DEFAULT '[]',
          enabled INTEGER NOT NULL DEFAULT 1,
          created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS repository_automation_runs (
          id TEXT PRIMARY KEY,
          rule_id TEXT NOT NULL REFERENCES repository_automation_rules(id) ON DELETE CASCADE,
          source_event_id TEXT NOT NULL,
          workflow_run_id TEXT NOT NULL DEFAULT '',
          status TEXT NOT NULL,
          result_json TEXT NOT NULL DEFAULT '{}',
          created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          UNIQUE(rule_id, source_event_id)
        );
        """)


def _patterns(value, default):
    if value is None:
        return default
    if not isinstance(value, list) or not value or len(value) > 100:
        raise ValueError("Path patterns must be a non-empty list of at most 100 patterns")
    result = []
    for pattern in value:
        if not isinstance(pattern, str) or not pattern or len(pattern) > 240:
            raise ValueError("Invalid path pattern")
        if pattern.startswith("/") or ".." in pattern.split("/"):
            raise ValueError("Path patterns must be relative and cannot traverse directories")
        result.append(pattern)
    return result


def add_rule(source_id, name, workflow_id, include=None, exclude=None):
    source = git_sources.get_source(source_id)
    if not source:
        raise ValueError("Git source not found")
    with connect() as db:
        workflow = db.execute(
            "SELECT id,enabled FROM workflows WHERE id=?", (workflow_id,)
        ).fetchone()
    if not workflow or not workflow["enabled"]:
        raise ValueError("Workflow not found or disabled")
    name = str(name or "").strip()
    if not name or len(name) > 120:
        raise ValueError("Rule name must contain 1 to 120 characters")
    includes = _patterns(include, ["**"])
    excludes = _patterns(exclude, []) if exclude else []
    rule_id = str(uuid.uuid4())
    with connect() as db:
        db.execute(
            "INSERT INTO repository_automation_rules"
            "(id,source_id,name,workflow_id,include_json,exclude_json) VALUES(?,?,?,?,?,?)",
            (rule_id, source_id, name, workflow_id,
             json.dumps(includes), json.dumps(excludes)),
        )
    return get_rule(rule_id)


def get_rule(rule_id):
    with connect() as db:
        row = db.execute(
            "SELECT * FROM repository_automation_rules WHERE id=?", (rule_id,)
        ).fetchone()
    if not row:
        return None
    item = dict(row)
    item["include"] = json.loads(item.pop("include_json"))
    item["exclude"] = json.loads(item.pop("exclude_json"))
    return item


def list_rules(source_id=None):
    with connect() as db:
        if source_id:
            rows = db.execute(
                "SELECT id FROM repository_automation_rules WHERE source_id=? ORDER BY created_at DESC",
                (source_id,),
            ).fetchall()
        else:
            rows = db.execute(
                "SELECT id FROM repository_automation_rules ORDER BY created_at DESC"
            ).fetchall()
    return [get_rule(row["id"]) for row in rows]


def set_rule_enabled(rule_id, enabled):
    with connect() as db:
        cur = db.execute(
            "UPDATE repository_automation_rules SET enabled=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (1 if enabled else 0, rule_id),
        )
    return cur.rowcount == 1


def remove_rule(rule_id):
    with connect() as db:
        cur = db.execute("DELETE FROM repository_automation_rules WHERE id=?", (rule_id,))
    return cur.rowcount == 1



def process_sync_result(sync_result):
    """Dispatch matching rules once per persisted Git event.

    Initial syncs only establish a baseline. A force-push/history rewrite
    triggers a full rule rescan because the precise changed-path diff is unknown.
    """
    if not isinstance(sync_result, dict):
        raise ValueError("sync_result must be an object")
    if sync_result.get("initial") or not sync_result.get("changed"):
        return []
    event_id = sync_result.get("event_id")
    source_id = sync_result.get("source_id")
    new_sha = sync_result.get("new_sha")
    if not event_id or not source_id or not new_sha:
        raise ValueError("sync_result is missing source event identity")
    source = git_sources.get_source(source_id)
    if not source:
        raise ValueError("Git source not found")
    outcomes = []
    for rule in list_rules(source_id):
        if not rule["enabled"]:
            continue
        paths = sync_result.get("changed_paths") or []
        rewrite = bool(sync_result.get("history_rewritten"))
        matched = git_sources.matching_paths(paths, rule["include"], rule["exclude"])
        if not matched and not rewrite:
            continue
        with connect() as db:
            prior = db.execute(
                "SELECT id,status FROM repository_automation_runs "
                "WHERE rule_id=? AND source_event_id=?", (rule["id"], event_id)
            ).fetchone()
        if prior:
            outcomes.append({"rule_id": rule["id"], "status": "duplicate",
                             "automation_run_id": prior["id"]})
            continue
        automation_run_id = str(uuid.uuid4())
        with connect() as db:
            inserted = db.execute(
                "INSERT OR IGNORE INTO repository_automation_runs"
                "(id,rule_id,source_event_id,status) VALUES(?,?,?,'dispatching')",
                (automation_run_id, rule["id"], event_id),
            )
        if inserted.rowcount != 1:
            outcomes.append({"rule_id": rule["id"], "status": "duplicate"})
            continue
        try:
            workflow_result = workflows.run(rule["workflow_id"], {
                "source_id": source_id,
                "repository_url": source["clone_url"],
                "ref": source["ref"],
                "commit_sha": new_sha,
                "changed_paths_json": json.dumps(matched),
                "history_rewritten": "true" if rewrite else "false",
                "source_event_id": event_id,
            })
            status = workflow_result.get("status", "submitted")
            with connect() as db:
                db.execute(
                    "UPDATE repository_automation_runs SET workflow_run_id=?,status=?,"
                    "result_json=? WHERE id=?",
                    (workflow_result.get("run_id", ""), status,
                     json.dumps(workflow_result, ensure_ascii=False), automation_run_id),
                )
            outcomes.append({
                "rule_id": rule["id"], "status": status,
                "automation_run_id": automation_run_id,
                "workflow_run_id": workflow_result.get("run_id"),
                "matched_paths": matched, "history_rewritten": rewrite,
            })
        except Exception as exc:
            with connect() as db:
                db.execute(
                    "UPDATE repository_automation_runs SET status='failed',result_json=? WHERE id=?",
                    (json.dumps({"error": str(exc)[:1000]}), automation_run_id),
                )
            outcomes.append({
                "rule_id": rule["id"], "status": "failed",
                "automation_run_id": automation_run_id,
            })
    return outcomes


def poll_all_sources(*, timeout=90, env=None):
    """One scheduler tick; call periodically from systemd timer or Kestra schedule."""
    results = []
    for source in git_sources.list_sources():
        if not source["enabled"]:
            continue
        try:
            synced = git_sources.sync_source(source["id"], timeout=timeout, env=env)
            dispatched = process_sync_result(synced)
            results.append({"source_id": source["id"], "sync": synced,
                            "automations": dispatched})
        except Exception as exc:
            # Keep processing other sources; do not include remote URLs or credentials.
            results.append({"source_id": source["id"], "status": "error",
                            "error": str(exc)[:500]})
    return results


def list_runs(rule_id=None, limit=100):
    if not isinstance(limit, int) or limit < 1 or limit > 500:
        raise ValueError("limit must be between 1 and 500")
    with connect() as db:
        if rule_id:
            rows = db.execute(
                "SELECT * FROM repository_automation_runs WHERE rule_id=? "
                "ORDER BY created_at DESC LIMIT ?", (rule_id, limit)
            ).fetchall()
        else:
            rows = db.execute(
                "SELECT * FROM repository_automation_runs ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        item["result"] = json.loads(item.pop("result_json") or "{}")
        result.append(item)
    return result
