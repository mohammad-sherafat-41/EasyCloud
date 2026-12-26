"""SQLite persistence for LLM providers, agent sessions, messages, tool calls, and approvals."""
from __future__ import annotations

import json
import os
import time
import uuid
from typing import Any

from auth_db import connect
from integrations_db import _open, _seal

PROVIDER_TYPES = ("openai", "anthropic", "gemini", "ollama")


def initialize() -> None:
    with connect() as db:
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS llm_providers (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              name TEXT NOT NULL,
              provider_type TEXT NOT NULL CHECK(provider_type IN ('openai','anthropic','gemini','ollama')),
              base_url TEXT NOT NULL DEFAULT '',
              model TEXT NOT NULL,
              api_key_ciphertext TEXT NOT NULL DEFAULT '',
              is_default INTEGER NOT NULL DEFAULT 0,
              created_at INTEGER NOT NULL,
              updated_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS agent_sessions (
              id TEXT PRIMARY KEY,
              username TEXT NOT NULL,
              title TEXT NOT NULL DEFAULT 'New Agent Session',
              provider_id INTEGER REFERENCES llm_providers(id) ON DELETE SET NULL,
              status TEXT NOT NULL DEFAULT 'idle',
              created_at INTEGER NOT NULL,
              updated_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_agent_sessions_user ON agent_sessions(username, updated_at DESC);
            CREATE TABLE IF NOT EXISTS agent_messages (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              session_id TEXT NOT NULL REFERENCES agent_sessions(id) ON DELETE CASCADE,
              role TEXT NOT NULL CHECK(role IN ('user','assistant','tool','system')),
              content TEXT NOT NULL DEFAULT '',
              tool_calls_json TEXT NOT NULL DEFAULT '[]',
              created_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_agent_messages_session ON agent_messages(session_id, id ASC);
            CREATE TABLE IF NOT EXISTS agent_tool_calls (
              id TEXT PRIMARY KEY,
              session_id TEXT NOT NULL REFERENCES agent_sessions(id) ON DELETE CASCADE,
              message_id INTEGER,
              tool_name TEXT NOT NULL,
              arguments_json TEXT NOT NULL DEFAULT '{}',
              status TEXT NOT NULL DEFAULT 'running',
              result_json TEXT NOT NULL DEFAULT '{}',
              duration_ms INTEGER NOT NULL DEFAULT 0,
              created_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_agent_tool_calls_session ON agent_tool_calls(session_id, created_at ASC);
            CREATE TABLE IF NOT EXISTS agent_approvals (
              id TEXT PRIMARY KEY,
              session_id TEXT NOT NULL REFERENCES agent_sessions(id) ON DELETE CASCADE,
              tool_call_id TEXT NOT NULL,
              tool_name TEXT NOT NULL,
              arguments_json TEXT NOT NULL DEFAULT '{}',
              status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','approved','rejected')),
              decided_by TEXT NOT NULL DEFAULT '',
              created_at INTEGER NOT NULL,
              decided_at INTEGER
            );
            CREATE INDEX IF NOT EXISTS idx_agent_approvals_session ON agent_approvals(session_id, created_at ASC);
            """
        )


def _default_base_url(provider_type: str) -> str:
    defaults = {
        "openai": "https://api.openai.com/v1",
        "anthropic": "https://api.anthropic.com",
        "gemini": "https://generativelanguage.googleapis.com",
        "ollama": "http://127.0.0.1:11434",
    }
    return defaults.get(provider_type, "")


def add_provider(
    name: str,
    provider_type: str,
    model: str,
    *,
    base_url: str = "",
    api_key: str = "",
    is_default: bool = False,
) -> dict[str, Any]:
    name = str(name or "").strip()
    provider_type = str(provider_type or "").strip().lower()
    model = str(model or "").strip()
    base_url = str(base_url or "").strip().rstrip("/") or _default_base_url(provider_type)
    if not name or provider_type not in PROVIDER_TYPES or not model:
        raise ValueError("Valid name, provider_type, and model are required")
    if provider_type != "ollama" and not api_key:
        raise ValueError("API key is required for non-Ollama providers")
    sealed = _seal(api_key) if api_key else ""
    now = int(time.time())
    with connect() as db:
        if is_default or db.execute("SELECT COUNT(*) FROM llm_providers").fetchone()[0] == 0:
            db.execute("UPDATE llm_providers SET is_default=0")
            is_default = True
        cur = db.execute(
            """INSERT INTO llm_providers(name,provider_type,base_url,model,api_key_ciphertext,is_default,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?)""",
            (name, provider_type, base_url, model, sealed, 1 if is_default else 0, now, now),
        )
        return {
            "id": cur.lastrowid,
            "name": name,
            "provider_type": provider_type,
            "base_url": base_url,
            "model": model,
            "has_api_key": bool(sealed),
            "is_default": bool(is_default),
            "created_at": now,
        }


def list_providers() -> list[dict[str, Any]]:
    with connect() as db:
        rows = db.execute("SELECT * FROM llm_providers ORDER BY is_default DESC, id DESC").fetchall()
        return [
            {
                "id": r["id"],
                "name": r["name"],
                "provider_type": r["provider_type"],
                "base_url": r["base_url"],
                "model": r["model"],
                "has_api_key": bool(r["api_key_ciphertext"]),
                "is_default": bool(r["is_default"]),
                "created_at": r["created_at"],
            }
            for r in rows
        ]


def delete_provider(provider_id: int) -> bool:
    with connect() as db:
        cur = db.execute("DELETE FROM llm_providers WHERE id=?", (int(provider_id),))
        return cur.rowcount > 0


def resolve_provider(provider_id: int | None = None) -> dict[str, Any] | None:
    with connect() as db:
        if provider_id:
            row = db.execute("SELECT * FROM llm_providers WHERE id=?", (int(provider_id),)).fetchone()
        else:
            row = db.execute("SELECT * FROM llm_providers ORDER BY is_default DESC, id DESC LIMIT 1").fetchone()
    if row:
        api_key = _open(row["api_key_ciphertext"]) if row["api_key_ciphertext"] else ""
        return {
            "id": row["id"],
            "name": row["name"],
            "provider_type": row["provider_type"],
            "base_url": row["base_url"] or _default_base_url(row["provider_type"]),
            "model": row["model"],
            "api_key": api_key,
        }
    # Env fallback
    if os.environ.get("OPENAI_API_KEY"):
        return {
            "id": None,
            "name": "Env OpenAI",
            "provider_type": "openai",
            "base_url": os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/"),
            "model": os.environ.get("OPENAI_MODEL", "gpt-4o-mini"),
            "api_key": os.environ["OPENAI_API_KEY"],
        }
    if os.environ.get("ANTHROPIC_API_KEY"):
        return {
            "id": None,
            "name": "Env Anthropic",
            "provider_type": "anthropic",
            "base_url": os.environ.get("ANTHROPIC_BASE_URL", "https://api.anthropic.com").rstrip("/"),
            "model": os.environ.get("ANTHROPIC_MODEL", "claude-3-5-sonnet-latest"),
            "api_key": os.environ["ANTHROPIC_API_KEY"],
        }
    if os.environ.get("GEMINI_API_KEY"):
        return {
            "id": None,
            "name": "Env Gemini",
            "provider_type": "gemini",
            "base_url": "https://generativelanguage.googleapis.com",
            "model": os.environ.get("GEMINI_MODEL", "gemini-2.5-flash"),
            "api_key": os.environ["GEMINI_API_KEY"],
        }
    if os.environ.get("OLLAMA_BASE_URL"):
        return {
            "id": None,
            "name": "Env Ollama",
            "provider_type": "ollama",
            "base_url": os.environ["OLLAMA_BASE_URL"].rstrip("/"),
            "model": os.environ.get("OLLAMA_MODEL", "llama3.1"),
            "api_key": "",
        }
    return None


def create_session(username: str, title: str = "New Agent Session", provider_id: int | None = None) -> dict[str, Any]:
    sid = str(uuid.uuid4())
    now = int(time.time())
    with connect() as db:
        db.execute(
            "INSERT INTO agent_sessions(id,username,title,provider_id,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
            (sid, username, (title or "New Agent Session")[:120], provider_id, "idle", now, now),
        )
    return get_session(sid, username)


def list_sessions(username: str) -> list[dict[str, Any]]:
    with connect() as db:
        rows = db.execute(
            "SELECT * FROM agent_sessions WHERE username=? ORDER BY updated_at DESC LIMIT 50",
            (username,),
        ).fetchall()
        return [dict(r) for r in rows]


def get_session(session_id: str, username: str | None = None) -> dict[str, Any] | None:
    with connect() as db:
        if username is not None:
            row = db.execute("SELECT * FROM agent_sessions WHERE id=? AND username=?", (session_id, username)).fetchone()
        else:
            row = db.execute("SELECT * FROM agent_sessions WHERE id=?", (session_id,)).fetchone()
        return dict(row) if row else None


def delete_session(session_id: str, username: str) -> bool:
    with connect() as db:
        cur = db.execute("DELETE FROM agent_sessions WHERE id=? AND username=?", (session_id, username))
        return cur.rowcount > 0


def update_session_status(session_id: str, status: str, title: str | None = None) -> None:
    now = int(time.time())
    with connect() as db:
        if title is not None:
            db.execute("UPDATE agent_sessions SET status=?, title=?, updated_at=? WHERE id=?", (status, title[:120], now, session_id))
        else:
            db.execute("UPDATE agent_sessions SET status=?, updated_at=? WHERE id=?", (status, now, session_id))


def add_message(session_id: str, role: str, content: str, tool_calls: list[dict[str, Any]] | None = None) -> int:
    now = int(time.time())
    with connect() as db:
        cur = db.execute(
            "INSERT INTO agent_messages(session_id,role,content,tool_calls_json,created_at) VALUES(?,?,?,?,?)",
            (session_id, role, content or "", json.dumps(tool_calls or [], ensure_ascii=False), now),
        )
        db.execute("UPDATE agent_sessions SET updated_at=? WHERE id=?", (now, session_id))
        return int(cur.lastrowid)


def get_session_detail(session_id: str, username: str) -> dict[str, Any] | None:
    sess = get_session(session_id, username)
    if not sess:
        return None
    with connect() as db:
        msgs = [
            {
                "id": r["id"],
                "role": r["role"],
                "content": r["content"],
                "tool_calls": json.loads(r["tool_calls_json"] or "[]"),
                "created_at": r["created_at"],
            }
            for r in db.execute("SELECT * FROM agent_messages WHERE session_id=? ORDER BY id ASC", (session_id,)).fetchall()
        ]
        tool_calls = [
            {
                "id": r["id"],
                "message_id": r["message_id"],
                "tool_name": r["tool_name"],
                "arguments": json.loads(r["arguments_json"] or "{}"),
                "status": r["status"],
                "result": json.loads(r["result_json"] or "{}"),
                "duration_ms": r["duration_ms"],
                "created_at": r["created_at"],
            }
            for r in db.execute("SELECT * FROM agent_tool_calls WHERE session_id=? ORDER BY created_at ASC", (session_id,)).fetchall()
        ]
        approvals = [
            {
                "id": r["id"],
                "tool_call_id": r["tool_call_id"],
                "tool_name": r["tool_name"],
                "arguments": json.loads(r["arguments_json"] or "{}"),
                "status": r["status"],
                "decided_by": r["decided_by"],
                "created_at": r["created_at"],
                "decided_at": r["decided_at"],
            }
            for r in db.execute("SELECT * FROM agent_approvals WHERE session_id=? ORDER BY created_at ASC", (session_id,)).fetchall()
        ]
    return {"session": sess, "messages": msgs, "tool_calls": tool_calls, "approvals": approvals}


def create_tool_call(session_id: str, tool_name: str, arguments: dict[str, Any], message_id: int | None = None) -> str:
    tc_id = str(uuid.uuid4())
    now = int(time.time())
    with connect() as db:
        db.execute(
            """INSERT INTO agent_tool_calls(id,session_id,message_id,tool_name,arguments_json,status,result_json,duration_ms,created_at)
               VALUES(?,?,?,?,?,'running','{}',0,?)""",
            (tc_id, session_id, message_id, tool_name, json.dumps(arguments or {}, ensure_ascii=False), now),
        )
    return tc_id


def update_tool_call(tc_id: str, status: str, result: Any = None, duration_ms: int = 0) -> None:
    with connect() as db:
        db.execute(
            "UPDATE agent_tool_calls SET status=?, result_json=?, duration_ms=? WHERE id=?",
            (status, json.dumps(result if result is not None else {}, ensure_ascii=False, default=str), int(duration_ms), tc_id),
        )


def create_approval(session_id: str, tool_call_id: str, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    aid = str(uuid.uuid4())
    now = int(time.time())
    with connect() as db:
        db.execute(
            """INSERT INTO agent_approvals(id,session_id,tool_call_id,tool_name,arguments_json,status,created_at)
               VALUES(?,?,?,?,?,'pending',?)""",
            (aid, session_id, tool_call_id, tool_name, json.dumps(arguments or {}, ensure_ascii=False), now),
        )
    return {
        "id": aid,
        "session_id": session_id,
        "tool_call_id": tool_call_id,
        "tool_name": tool_name,
        "arguments": arguments or {},
        "status": "pending",
        "created_at": now,
    }


def get_approval(approval_id: str) -> dict[str, Any] | None:
    with connect() as db:
        row = db.execute("SELECT * FROM agent_approvals WHERE id=?", (approval_id,)).fetchone()
        if not row:
            return None
        d = dict(row)
        d["arguments"] = json.loads(d.pop("arguments_json") or "{}")
        return d


def decide_approval(approval_id: str, decision: str, decided_by: str) -> dict[str, Any] | None:
    status = "approved" if decision == "approve" else "rejected"
    now = int(time.time())
    with connect() as db:
        cur = db.execute(
            "UPDATE agent_approvals SET status=?, decided_by=?, decided_at=? WHERE id=? AND status='pending'",
            (status, decided_by, now, approval_id),
        )
        if cur.rowcount == 0:
            return None
    return get_approval(approval_id)
