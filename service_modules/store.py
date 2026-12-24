"""Shared SQLite metadata store for service modules."""
import json
import os
import sqlite3
from pathlib import Path

DB_PATH = Path(os.environ.get("SERVICE_MODULES_DB_PATH", "/opt/apps/server-dashboard/services.sqlite3"))

def connect():
    db_path = Path(os.environ["SERVICE_MODULES_DB_PATH"]) if "SERVICE_MODULES_DB_PATH" in os.environ else DB_PATH
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(db_path, timeout=15)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA journal_mode=WAL")
    try: os.chmod(db_path, 0o600)
    except OSError: pass
    return db

def initialize():
    with connect() as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS actions (
          id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
          handler TEXT NOT NULL, config_json TEXT NOT NULL DEFAULT '{}',
          input_schema_json TEXT NOT NULL DEFAULT '{}', enabled INTEGER NOT NULL DEFAULT 1,
          created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS functions (
          id TEXT PRIMARY KEY, name TEXT NOT NULL, runtime TEXT NOT NULL, source_path TEXT NOT NULL,
          entrypoint TEXT NOT NULL, timeout_seconds INTEGER NOT NULL DEFAULT 30,
          memory_mb INTEGER NOT NULL DEFAULT 128, enabled INTEGER NOT NULL DEFAULT 1,
          created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS db_connections (
          id TEXT PRIMARY KEY, name TEXT NOT NULL, provider TEXT NOT NULL, config_json TEXT NOT NULL,
          enabled INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS workflows (
          id TEXT PRIMARY KEY, name TEXT NOT NULL, definition_json TEXT NOT NULL,
          enabled INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS workflow_runs (
          id TEXT PRIMARY KEY, workflow_id TEXT NOT NULL, status TEXT NOT NULL,
          result_json TEXT NOT NULL DEFAULT '{}', error TEXT NOT NULL DEFAULT '',
          started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, finished_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_workflow_runs_workflow ON workflow_runs(workflow_id, started_at DESC);
        """)

def encode(value): return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
def decode(value, fallback=None):
    try: return json.loads(value)
    except (TypeError, ValueError): return {} if fallback is None else fallback
