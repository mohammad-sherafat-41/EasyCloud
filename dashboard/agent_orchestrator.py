"""Server-side Agentic Orchestrator connecting Dashboard users, LLM providers, and MCP tools."""
from __future__ import annotations

import json
import os
import queue
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

import agent_db
import llm_client
from auth_db import audit

_LOCK = threading.Lock()
_SUBSCRIBERS: dict[str, list[queue.Queue]] = {}
_APPROVAL_WAITERS: dict[str, dict[str, Any]] = {}
_CANCEL_FLAGS: dict[str, threading.Event] = {}


def _mcp_url() -> str:
    return os.environ.get("EASYCLOUD_MCP_URL", "http://127.0.0.1:8095/mcp")


def _internal_secret() -> str:
    if os.environ.get("EASYCLOUD_INTERNAL_SECRET"):
        return os.environ["EASYCLOUD_INTERNAL_SECRET"]
    if os.environ.get("MCP_API_TOKEN"):
        return os.environ["MCP_API_TOKEN"]
    env_file = Path(os.environ.get("EASYCLOUD_ENV_FILE", "/opt/apps/ai-automation/.env"))
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            if line.startswith("MCP_API_TOKEN="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def _mcp_rpc(method: str, params: dict[str, Any] | None, *, actor: str, role: str, approved: bool = False) -> dict[str, Any]:
    body = json.dumps({"jsonrpc": "2.0", "id": int(time.time() * 1000), "method": method, "params": params or {}}).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "X-EasyCloud-Internal-Secret": _internal_secret(),
        "X-EasyCloud-Actor": actor,
        "X-EasyCloud-Role": role,
    }
    if approved:
        headers["X-EasyCloud-Approved"] = "true"
    req = urllib.request.Request(_mcp_url(), data=body, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=180) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        if "error" in data:
            raise RuntimeError(data["error"].get("message", "MCP RPC error"))
        return data.get("result") or {}


def subscribe(session_id: str) -> queue.Queue:
    q: queue.Queue = queue.Queue(maxsize=256)
    with _LOCK:
        _SUBSCRIBERS.setdefault(session_id, []).append(q)
    return q


def unsubscribe(session_id: str, q: queue.Queue) -> None:
    with _LOCK:
        subs = _SUBSCRIBERS.get(session_id) or []
        if q in subs:
            subs.remove(q)


def _publish(session_id: str, event: str, data: Any) -> None:
    with _LOCK:
        subs = list(_SUBSCRIBERS.get(session_id) or [])
    payload = {"event": event, "data": data}
    for q in subs:
        try:
            q.put_nowait(payload)
        except queue.Full:
            pass


def cancel_session(session_id: str) -> None:
    with _LOCK:
        ev = _CANCEL_FLAGS.get(session_id)
        if ev:
            ev.set()
    agent_db.update_session_status(session_id, "idle")
    _publish(session_id, "status", {"status": "idle", "cancelled": True})


def resolve_approval(approval_id: str, decision: str, decided_by: str) -> dict[str, Any] | None:
    updated = agent_db.decide_approval(approval_id, decision, decided_by)
    if not updated:
        return None
    with _LOCK:
        waiter = _APPROVAL_WAITERS.get(approval_id)
        if waiter:
            waiter["decision"] = updated["status"]
            waiter["event"].set()
    _publish(updated["session_id"], "approval_resolved", updated)
    return updated


def _system_prompt(user: dict[str, Any], lang: str) -> str:
    lang_note = "Respond in Persian (Farsi) unless the user writes in English." if lang == "fa" else "Respond in English unless the user writes in another language."
    return (
        f"You are EasyCloud Agent, an autonomous cloud operations assistant.\n"
        f"Current operator: {user.get('username')} (role: {user.get('role')}).\n"
        f"You manage the server, projects, Docker Compose, Kubernetes, databases, functions, workflows, Git automation, artifacts, and gateway tools exclusively via the provided MCP tools.\n"
        f"Always inspect state with read-only tools before mutating resources. Never invent IDs or outputs.\n"
        f"{lang_note}"
    )


def _build_llm_history(session_id: str, user: dict[str, Any], lang: str) -> list[dict[str, Any]]:
    detail = agent_db.get_session_detail(session_id, user["username"])
    msgs: list[dict[str, Any]] = [{"role": "system", "content": _system_prompt(user, lang)}]
    if not detail:
        return msgs
    for m in detail["messages"]:
        if m["role"] in ("user", "assistant", "tool"):
            entry: dict[str, Any] = {"role": m["role"], "content": m["content"]}
            if m.get("tool_calls"):
                if m["role"] == "tool":
                    meta = m["tool_calls"][0] if isinstance(m["tool_calls"], list) and m["tool_calls"] else {}
                    entry["tool_call_id"] = meta.get("id", "call_0")
                    entry["tool_name"] = meta.get("name", "tool")
                else:
                    entry["tool_calls"] = m["tool_calls"]
            msgs.append(entry)
    return msgs


def _run_turn(session_id: str, user: dict[str, Any], provider_id: int | None, lang: str, cancel_ev: threading.Event) -> None:
    username = user["username"]
    role = user.get("role", "viewer")
    try:
        agent_db.update_session_status(session_id, "running")
        _publish(session_id, "status", {"status": "running"})

        provider = agent_db.resolve_provider(provider_id)
        if not provider:
            raise RuntimeError("No LLM provider configured. Add one in AI Provider Settings.")

        tools_res = _mcp_rpc("tools/list", {}, actor=username, role=role)
        tools = tools_res.get("tools") or []
        history = _build_llm_history(session_id, user, lang)

        for _step in range(10):
            if cancel_ev.is_set():
                break
            final_text = ""
            pending_calls: list[dict[str, Any]] = []

            for evt in llm_client.stream_chat(provider, history, tools):
                if cancel_ev.is_set():
                    break
                if evt["type"] == "token":
                    final_text += evt["text"]
                    _publish(session_id, "token", {"text": evt["text"]})
                elif evt["type"] == "tool_calls":
                    pending_calls = evt["calls"]
                    if evt.get("text"):
                        final_text = evt["text"]
                elif evt["type"] == "done":
                    final_text = evt.get("text", final_text)

            if cancel_ev.is_set():
                break

            if not pending_calls:
                agent_db.add_message(session_id, "assistant", final_text)
                agent_db.update_session_status(session_id, "idle")
                _publish(session_id, "assistant_done", {"content": final_text})
                _publish(session_id, "status", {"status": "idle"})
                return

            msg_id = agent_db.add_message(session_id, "assistant", final_text, pending_calls)
            history.append({"role": "assistant", "content": final_text, "tool_calls": pending_calls})

            for tc in pending_calls:
                if cancel_ev.is_set():
                    break
                tname = tc["name"]
                targs = tc.get("arguments") or {}
                tc_id = agent_db.create_tool_call(session_id, tname, targs, message_id=msg_id)
                _publish(session_id, "tool_start", {"id": tc_id, "tool_name": tname, "arguments": targs})
                t0 = time.monotonic()
                try:
                    res = _mcp_rpc("tools/call", {"name": tname, "arguments": targs}, actor=username, role=role, approved=False)
                    meta = res.get("_meta") or {}
                    if meta.get("approvalRequired"):
                        approval = agent_db.create_approval(session_id, tc_id, tname, targs)
                        agent_db.update_tool_call(tc_id, "waiting_approval", {"approval_id": approval["id"]}, 0)
                        agent_db.update_session_status(session_id, "waiting_approval")
                        _publish(session_id, "approval_required", approval)
                        _publish(session_id, "status", {"status": "waiting_approval"})

                        wait_ev = threading.Event()
                        with _LOCK:
                            _APPROVAL_WAITERS[approval["id"]] = {"event": wait_ev, "decision": None}

                        deadline = time.monotonic() + 600
                        while not wait_ev.is_set() and not cancel_ev.is_set() and time.monotonic() < deadline:
                            wait_ev.wait(timeout=0.5)

                        with _LOCK:
                            waiter = _APPROVAL_WAITERS.pop(approval["id"], None)
                        decision = waiter.get("decision") if waiter else "rejected"

                        agent_db.update_session_status(session_id, "running")
                        _publish(session_id, "status", {"status": "running"})

                        if cancel_ev.is_set() or decision != "approved":
                            rej = {"rejected": True, "tool": tname, "reason": "Operator rejected execution" if decision == "rejected" else "Approval timed out or cancelled"}
                            dur = int((time.monotonic() - t0) * 1000)
                            agent_db.update_tool_call(tc_id, "rejected", rej, dur)
                            _publish(session_id, "tool_result", {"id": tc_id, "tool_name": tname, "status": "rejected", "result": rej, "duration_ms": dur})
                            res_text = json.dumps(rej)
                        else:
                            res = _mcp_rpc("tools/call", {"name": tname, "arguments": targs}, actor=username, role=role, approved=True)
                            dur = int((time.monotonic() - t0) * 1000)
                            is_err = bool(res.get("isError"))
                            res_text = "\n".join(c.get("text", "") for c in res.get("content") or [])
                            agent_db.update_tool_call(tc_id, "error" if is_err else "completed", {"text": res_text}, dur)
                            _publish(session_id, "tool_result", {"id": tc_id, "tool_name": tname, "status": "error" if is_err else "completed", "result": {"text": res_text}, "duration_ms": dur})
                            audit(user, f"agent.mcp.{tname}", target=json.dumps(targs)[:200])
                    else:
                        dur = int((time.monotonic() - t0) * 1000)
                        is_err = bool(res.get("isError"))
                        res_text = "\n".join(c.get("text", "") for c in res.get("content") or [])
                        agent_db.update_tool_call(tc_id, "error" if is_err else "completed", {"text": res_text}, dur)
                        _publish(session_id, "tool_result", {"id": tc_id, "tool_name": tname, "status": "error" if is_err else "completed", "result": {"text": res_text}, "duration_ms": dur})
                        audit(user, f"agent.mcp.{tname}", target=json.dumps(targs)[:200])
                except Exception as exc:
                    dur = int((time.monotonic() - t0) * 1000)
                    res_text = json.dumps({"error": str(exc)})
                    agent_db.update_tool_call(tc_id, "error", {"error": str(exc)}, dur)
                    _publish(session_id, "tool_result", {"id": tc_id, "tool_name": tname, "status": "error", "result": {"error": str(exc)}, "duration_ms": dur})

                agent_db.add_message(session_id, "tool", res_text, [{"id": tc["id"], "name": tname}])
                history.append({"role": "tool", "tool_call_id": tc["id"], "tool_name": tname, "content": res_text})

        agent_db.update_session_status(session_id, "idle")
        _publish(session_id, "status", {"status": "idle"})
    except Exception as exc:
        agent_db.update_session_status(session_id, "error")
        _publish(session_id, "error", {"error": str(exc)})
        _publish(session_id, "status", {"status": "error"})


def start_turn(session_id: str, user: dict[str, Any], prompt: str, *, provider_id: int | None = None, lang: str = "fa") -> None:
    sess = agent_db.get_session(session_id, user["username"])
    if not sess:
        raise ValueError("Session not found")
    agent_db.add_message(session_id, "user", prompt)
    if sess.get("title") in ("New Agent Session", "نشست جدید", ""):
        agent_db.update_session_status(session_id, "running", title=prompt.strip()[:60] or "Agent Session")
    cancel_ev = threading.Event()
    with _LOCK:
        _CANCEL_FLAGS[session_id] = cancel_ev
    t = threading.Thread(
        target=_run_turn,
        args=(session_id, user, provider_id or sess.get("provider_id"), lang, cancel_ev),
        daemon=True,
    )
    t.start()
