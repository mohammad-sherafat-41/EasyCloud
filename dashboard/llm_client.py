"""Pure-stdlib streaming LLM client supporting OpenAI-compatible, Anthropic, Gemini, and Ollama."""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any, Iterator


def _iter_sse_json(resp) -> Iterator[dict[str, Any]]:
    for raw_line in resp:
        line = raw_line.decode("utf-8", errors="replace").strip()
        if not line or line.startswith(":"):
            continue
        if line.startswith("data:"):
            payload = line[5:].strip()
            if payload == "[DONE]":
                break
            try:
                yield json.loads(payload)
            except json.JSONDecodeError:
                continue


def _openai_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for m in messages:
        role = m["role"]
        if role == "tool":
            out.append({"role": "tool", "tool_call_id": m.get("tool_call_id", "call_0"), "content": str(m.get("content", ""))})
        elif role == "assistant" and m.get("tool_calls"):
            out.append(
                {
                    "role": "assistant",
                    "content": m.get("content") or None,
                    "tool_calls": [
                        {
                            "id": tc["id"],
                            "type": "function",
                            "function": {"name": tc["name"], "arguments": json.dumps(tc.get("arguments") or {})},
                        }
                        for tc in m["tool_calls"]
                    ],
                }
            )
        else:
            out.append({"role": role, "content": str(m.get("content", ""))})
    return out


def _stream_openai(provider: dict[str, Any], messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    url = f"{provider['base_url'].rstrip('/')}/chat/completions"
    body: dict[str, Any] = {
        "model": provider["model"],
        "messages": _openai_messages(messages),
        "stream": True,
    }
    if tools:
        body["tools"] = [
            {
                "type": "function",
                "function": {
                    "name": t["name"],
                    "description": t.get("description", ""),
                    "parameters": t.get("inputSchema") or {"type": "object", "properties": {}},
                },
            }
            for t in tools
        ]
    headers = {"Content-Type": "application/json"}
    if provider.get("api_key"):
        headers["Authorization"] = f"Bearer {provider['api_key']}"
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")
    text_parts: list[str] = []
    tc_acc: dict[int, dict[str, Any]] = {}
    with urllib.request.urlopen(req, timeout=180) as resp:
        for evt in _iter_sse_json(resp):
            choices = evt.get("choices") or []
            if not choices:
                continue
            delta = choices[0].get("delta") or {}
            if delta.get("content"):
                tok = delta["content"]
                text_parts.append(tok)
                yield {"type": "token", "text": tok}
            for tc in delta.get("tool_calls") or []:
                idx = int(tc.get("index", 0))
                slot = tc_acc.setdefault(idx, {"id": tc.get("id") or f"call_{idx}", "name": "", "args_str": ""})
                if tc.get("id"):
                    slot["id"] = tc["id"]
                fn = tc.get("function") or {}
                if fn.get("name"):
                    slot["name"] += fn["name"]
                if fn.get("arguments"):
                    slot["args_str"] += fn["arguments"]
    if tc_acc:
        calls = []
        for idx in sorted(tc_acc):
            slot = tc_acc[idx]
            try:
                args = json.loads(slot["args_str"]) if slot["args_str"].strip() else {}
            except json.JSONDecodeError:
                args = {"_raw": slot["args_str"]}
            calls.append({"id": slot["id"], "name": slot["name"], "arguments": args})
        yield {"type": "tool_calls", "calls": calls, "text": "".join(text_parts)}
    else:
        yield {"type": "done", "text": "".join(text_parts)}


def _stream_anthropic(provider: dict[str, Any], messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    url = f"{provider['base_url'].rstrip('/')}/v1/messages"
    system_prompt = ""
    anth_msgs: list[dict[str, Any]] = []
    for m in messages:
        if m["role"] == "system":
            system_prompt += (m.get("content") or "") + "\n"
        elif m["role"] == "tool":
            anth_msgs.append(
                {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": m.get("tool_call_id", "call_0"), "content": str(m.get("content", ""))}],
                }
            )
        elif m["role"] == "assistant" and m.get("tool_calls"):
            blocks: list[dict[str, Any]] = []
            if m.get("content"):
                blocks.append({"type": "text", "text": m["content"]})
            for tc in m["tool_calls"]:
                blocks.append({"type": "tool_use", "id": tc["id"], "name": tc["name"], "input": tc.get("arguments") or {}})
            anth_msgs.append({"role": "assistant", "content": blocks})
        else:
            anth_msgs.append({"role": m["role"], "content": str(m.get("content", ""))})
    body: dict[str, Any] = {
        "model": provider["model"],
        "max_tokens": 4096,
        "messages": anth_msgs,
        "stream": True,
    }
    if system_prompt.strip():
        body["system"] = system_prompt.strip()
    if tools:
        body["tools"] = [
            {
                "name": t["name"],
                "description": t.get("description", ""),
                "input_schema": t.get("inputSchema") or {"type": "object", "properties": {}},
            }
            for t in tools
        ]
    headers = {
        "Content-Type": "application/json",
        "x-api-key": provider.get("api_key", ""),
        "anthropic-version": "2023-06-01",
    }
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")
    text_parts: list[str] = []
    blocks_acc: dict[int, dict[str, Any]] = {}
    with urllib.request.urlopen(req, timeout=180) as resp:
        for evt in _iter_sse_json(resp):
            etype = evt.get("type")
            if etype == "content_block_start":
                idx = int(evt.get("index", 0))
                cb = evt.get("content_block") or {}
                if cb.get("type") == "tool_use":
                    blocks_acc[idx] = {"id": cb.get("id", f"call_{idx}"), "name": cb.get("name", ""), "json_str": ""}
            elif etype == "content_block_delta":
                idx = int(evt.get("index", 0))
                delta = evt.get("delta") or {}
                if delta.get("type") == "text_delta" and delta.get("text"):
                    tok = delta["text"]
                    text_parts.append(tok)
                    yield {"type": "token", "text": tok}
                elif delta.get("type") == "input_json_delta" and idx in blocks_acc:
                    blocks_acc[idx]["json_str"] += delta.get("partial_json", "")
    if blocks_acc:
        calls = []
        for idx in sorted(blocks_acc):
            slot = blocks_acc[idx]
            try:
                args = json.loads(slot["json_str"]) if slot["json_str"].strip() else {}
            except json.JSONDecodeError:
                args = {}
            calls.append({"id": slot["id"], "name": slot["name"], "arguments": args})
        yield {"type": "tool_calls", "calls": calls, "text": "".join(text_parts)}
    else:
        yield {"type": "done", "text": "".join(text_parts)}


def _stream_gemini(provider: dict[str, Any], messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    base = provider["base_url"].rstrip("/")
    url = f"{base}/v1beta/models/{provider['model']}:streamGenerateContent?alt=sse"
    system_parts: list[str] = []
    contents: list[dict[str, Any]] = []
    for m in messages:
        if m["role"] == "system":
            system_parts.append(str(m.get("content", "")))
        elif m["role"] == "tool":
            contents.append(
                {
                    "role": "user",
                    "parts": [{"functionResponse": {"name": m.get("tool_name", "tool"), "response": {"result": m.get("content", "")}}}],
                }
            )
        elif m["role"] == "assistant" and m.get("tool_calls"):
            parts: list[dict[str, Any]] = []
            if m.get("content"):
                parts.append({"text": m["content"]})
            for tc in m["tool_calls"]:
                parts.append({"functionCall": {"name": tc["name"], "args": tc.get("arguments") or {}}})
            contents.append({"role": "model", "parts": parts})
        else:
            contents.append({"role": "model" if m["role"] == "assistant" else "user", "parts": [{"text": str(m.get("content", ""))}]})
    body: dict[str, Any] = {"contents": contents}
    if system_parts:
        body["systemInstruction"] = {"parts": [{"text": "\n".join(system_parts)}]}
    if tools:
        body["tools"] = [
            {
                "functionDeclarations": [
                    {
                        "name": t["name"],
                        "description": t.get("description", ""),
                        "parameters": t.get("inputSchema") or {"type": "object", "properties": {}},
                    }
                    for t in tools
                ]
            }
        ]
    headers = {"Content-Type": "application/json", "x-goog-api-key": provider.get("api_key", "")}
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")
    text_parts: list[str] = []
    calls: list[dict[str, Any]] = []
    with urllib.request.urlopen(req, timeout=180) as resp:
        for evt in _iter_sse_json(resp):
            for cand in evt.get("candidates") or []:
                for part in (cand.get("content") or {}).get("parts") or []:
                    if part.get("text"):
                        tok = part["text"]
                        text_parts.append(tok)
                        yield {"type": "token", "text": tok}
                    if part.get("functionCall"):
                        fc = part["functionCall"]
                        calls.append({"id": f"call_{len(calls)}", "name": fc.get("name", ""), "arguments": fc.get("args") or {}})
    if calls:
        yield {"type": "tool_calls", "calls": calls, "text": "".join(text_parts)}
    else:
        yield {"type": "done", "text": "".join(text_parts)}


def _stream_ollama(provider: dict[str, Any], messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    url = f"{provider['base_url'].rstrip('/')}/api/chat"
    body: dict[str, Any] = {
        "model": provider["model"],
        "messages": _openai_messages(messages),
        "stream": True,
    }
    if tools:
        body["tools"] = [
            {
                "type": "function",
                "function": {
                    "name": t["name"],
                    "description": t.get("description", ""),
                    "parameters": t.get("inputSchema") or {"type": "object", "properties": {}},
                },
            }
            for t in tools
        ]
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers={"Content-Type": "application/json"}, method="POST")
    text_parts: list[str] = []
    calls: list[dict[str, Any]] = []
    with urllib.request.urlopen(req, timeout=180) as resp:
        for raw_line in resp:
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                evt = json.loads(line)
            except json.JSONDecodeError:
                continue
            msg = evt.get("message") or {}
            if msg.get("content"):
                tok = msg["content"]
                text_parts.append(tok)
                yield {"type": "token", "text": tok}
            for tc in msg.get("tool_calls") or []:
                fn = tc.get("function") or {}
                calls.append({"id": f"call_{len(calls)}", "name": fn.get("name", ""), "arguments": fn.get("arguments") or {}})
    if calls:
        yield {"type": "tool_calls", "calls": calls, "text": "".join(text_parts)}
    else:
        yield {"type": "done", "text": "".join(text_parts)}


def stream_chat(provider: dict[str, Any], messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    ptype = provider.get("provider_type", "openai")
    if ptype == "openai":
        yield from _stream_openai(provider, messages, tools)
    elif ptype == "anthropic":
        yield from _stream_anthropic(provider, messages, tools)
    elif ptype == "gemini":
        yield from _stream_gemini(provider, messages, tools)
    elif ptype == "ollama":
        yield from _stream_ollama(provider, messages, tools)
    else:
        raise ValueError(f"Unsupported provider_type: {ptype}")


def test_provider_connection(provider: dict[str, Any]) -> dict[str, Any]:
    tokens = []
    for evt in stream_chat(provider, [{"role": "user", "content": "Reply with OK"}], []):
        if evt["type"] == "token":
            tokens.append(evt["text"])
    return {"ok": True, "reply": "".join(tokens).strip()[:120]}
