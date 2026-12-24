"""FunctionAsService: bounded Docker-based function execution."""
import json
import os
import re
import subprocess
import uuid
from pathlib import Path
from .store import connect, initialize as initialize_store, encode

FUNCTION_ROOT = Path(os.environ.get("FUNCTIONS_ROOT", "/opt/apps/server-dashboard/functions")).resolve()
RUNTIMES = {
    "python": ("python:3.12-alpine", ["python"]),
    "nodejs": ("node:22-alpine", ["node"]),
    "php": ("php:8.3-cli-alpine", ["php"]),
    "go": ("golang:1.24-alpine", ["go", "run"]),
    "csharp": ("mcr.microsoft.com/dotnet/runtime:8.0", ["dotnet"]),
    "cpp": ("gcc:14", ["sh", "-lc"]),
}

def initialize(): initialize_store()

def register(name, runtime, source_path, entrypoint, timeout_seconds=30, memory_mb=128):
    runtime = runtime.lower()
    if runtime not in RUNTIMES: raise ValueError("Unsupported runtime. Choose: " + ", ".join(RUNTIMES))
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{1,79}", name): raise ValueError("Invalid function name")
    if not re.fullmatch(r"[a-zA-Z0-9_./-]{1,180}", entrypoint) or entrypoint.startswith("/") or ".." in Path(entrypoint).parts:
        raise ValueError("Entrypoint must be a safe relative path")
    root = FUNCTION_ROOT
    source = (root / source_path).resolve()
    if root not in source.parents or not source.is_dir(): raise ValueError("Source directory must exist under FUNCTIONS_ROOT")
    if not (source / entrypoint).is_file(): raise ValueError("Entrypoint does not exist in source directory")
    timeout_seconds = max(1, min(int(timeout_seconds), 300))
    memory_mb = max(32, min(int(memory_mb), 1024))
    fid = str(uuid.uuid4())
    with connect() as db:
        db.execute("INSERT INTO functions(id,name,runtime,source_path,entrypoint,timeout_seconds,memory_mb) VALUES(?,?,?,?,?,?,?)",
                   (fid,name,runtime,str(source),entrypoint,timeout_seconds,memory_mb))
    return get(fid)

def list_functions():
    with connect() as db:
        return [dict(r) for r in db.execute("SELECT id,name,runtime,entrypoint,timeout_seconds,memory_mb,enabled,created_at FROM functions ORDER BY created_at DESC")]

def get(function_id):
    with connect() as db: row = db.execute("SELECT * FROM functions WHERE id=?", (function_id,)).fetchone()
    return dict(row) if row else None

def set_enabled(function_id, enabled):
    with connect() as db: cur = db.execute("UPDATE functions SET enabled=?,updated_at=CURRENT_TIMESTAMP WHERE id=?", (1 if enabled else 0,function_id))
    return cur.rowcount == 1

def invoke(function_id, payload=None):
    fn = get(function_id)
    if not fn or not fn["enabled"]: raise ValueError("Function not found or disabled")
    runtime = RUNTIMES[fn["runtime"]]
    image, command = runtime
    source = Path(fn["source_path"]).resolve()
    if not source.is_dir(): raise RuntimeError("Function source directory is unavailable")
    entry = fn["entrypoint"]
    if fn["runtime"] == "cpp":
        command = ["sh", "-lc", "g++ -O2 -o /tmp/function /workspace/" + entry + " && /tmp/function"]
    elif fn["runtime"] == "csharp": command = command + ["/workspace/" + entry]
    else: command = command + ["/workspace/" + entry]
    args = [
        "docker","run","--rm","--network=none","--read-only","--cap-drop=ALL",
        "--security-opt=no-new-privileges","--pids-limit=64",f"--memory={fn['memory_mb']}m",
        "--cpus=0.50","--user=65534:65534","--tmpfs","/tmp:rw,noexec,nosuid,size=32m",
        "--mount",f"type=bind,src={source},dst=/workspace,readonly",
        "--workdir","/workspace","--env","FUNCTION_INPUT_JSON="+json.dumps(payload or {},separators=(",",":")),
        image,*command
    ]
    invocation_id = str(uuid.uuid4())
    try:
        proc = subprocess.run(args, text=True, capture_output=True, timeout=fn["timeout_seconds"], check=False)
    except FileNotFoundError as exc: raise RuntimeError("Docker is required to execute functions; registry operations remain available") from exc
    except subprocess.TimeoutExpired as exc: raise TimeoutError(f"Function timed out after {fn['timeout_seconds']} seconds") from exc
    if proc.returncode:
        raise RuntimeError((proc.stderr or proc.stdout or "Function failed")[-3000:])
    output = proc.stdout[-10000:]
    try: result = json.loads(output) if output.strip() else None
    except ValueError: result = output
    return {"invocation_id":invocation_id,"function_id":function_id,"result":result,"stderr":proc.stderr[-2000:]}
