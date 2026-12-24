"""Passive Git source synchronization without provider REST APIs.

Repository data is fetched into a temporary bare repository for each sync.
Only source metadata and the last observed commit are persisted.
Credentials should be supplied through the process environment (SSH agent,
Git credential helper, or proxy environment), never in clone URLs or logs.
"""
import fnmatch
import os
import re
import subprocess
import tempfile
import uuid
from pathlib import Path
from urllib.parse import urlsplit

from .store import connect

_ALLOWED_SCHEMES = {"https", "http", "ssh", "git"}
_SAFE_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")


def initialize():
    with connect() as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS git_sources (
          id TEXT PRIMARY KEY, name TEXT NOT NULL, clone_url TEXT NOT NULL,
          ref TEXT NOT NULL DEFAULT 'main', last_sha TEXT NOT NULL DEFAULT '',
          enabled INTEGER NOT NULL DEFAULT 1,
          created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS git_source_events (
          id TEXT PRIMARY KEY,
          source_id TEXT NOT NULL REFERENCES git_sources(id) ON DELETE CASCADE,
          old_sha TEXT NOT NULL DEFAULT '', new_sha TEXT NOT NULL,
          changed_paths_json TEXT NOT NULL DEFAULT '[]',
          history_rewritten INTEGER NOT NULL DEFAULT 0,
          created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          UNIQUE(source_id, old_sha, new_sha)
        );
        CREATE INDEX IF NOT EXISTS idx_git_source_events_source
          ON git_source_events(source_id, created_at DESC);
        """)


def _validate_clone_url(clone_url, allow_local_urls=False):
    if not isinstance(clone_url, str) or not clone_url.strip():
        raise ValueError("A Git clone URL is required")
    value = clone_url.strip()
    if "\n" in value or "\r" in value:
        raise ValueError("Invalid Git clone URL")
    if value.startswith(("/", "./", "../")) or re.match(r"^[A-Za-z]:[\\/]", value):
        if allow_local_urls:
            return value
        raise ValueError("Local filesystem repositories are disabled")
    if re.match(r"^[^/@\s]+@[^:/\s]+:.+$", value):
        if value.startswith("-"):
            raise ValueError("Invalid Git clone URL")
        return value
    parsed = urlsplit(value)
    if parsed.scheme not in _ALLOWED_SCHEMES or not parsed.hostname:
        raise ValueError("Clone URL must use HTTPS, HTTP, SSH or Git transport")
    if parsed.username or parsed.password:
        raise ValueError("Do not embed credentials in clone URLs; use a Git credential helper or SSH agent")
    if parsed.query or parsed.fragment:
        raise ValueError("Clone URL must not contain query parameters or fragments")
    return value


def _validate_ref(ref):
    if not isinstance(ref, str) or not _SAFE_REF.fullmatch(ref) or ref.startswith("-"):
        raise ValueError("Invalid Git branch or ref")
    if ".." in ref or ref.endswith("/") or "//" in ref or "@{" in ref:
        raise ValueError("Invalid Git branch or ref")
    return ref


def add_source(name, clone_url, ref="main", allow_local_urls=False):
    name = str(name or "").strip()
    if not name or len(name) > 120:
        raise ValueError("Source name must contain 1 to 120 characters")
    clone_url = _validate_clone_url(clone_url, allow_local_urls=allow_local_urls)
    ref = _validate_ref(ref)
    source_id = str(uuid.uuid4())
    with connect() as db:
        db.execute("INSERT INTO git_sources(id,name,clone_url,ref) VALUES(?,?,?,?)",
                   (source_id, name, clone_url, ref))
    return get_source(source_id)


def get_source(source_id):
    with connect() as db:
        row = db.execute(
            "SELECT id,name,clone_url,ref,last_sha,enabled,created_at,updated_at "
            "FROM git_sources WHERE id=?", (source_id,)
        ).fetchone()
    return dict(row) if row else None


def list_sources():
    with connect() as db:
        rows = db.execute(
            "SELECT id,name,clone_url,ref,last_sha,enabled,created_at,updated_at "
            "FROM git_sources ORDER BY created_at DESC"
        ).fetchall()
    return [dict(row) for row in rows]


def set_enabled(source_id, enabled):
    with connect() as db:
        cur = db.execute(
            "UPDATE git_sources SET enabled=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (1 if enabled else 0, source_id),
        )
    return cur.rowcount == 1


def remove_source(source_id):
    with connect() as db:
        cur = db.execute("DELETE FROM git_sources WHERE id=?", (source_id,))
    return cur.rowcount == 1


def _git(args, cwd, env, timeout):
    result = subprocess.run(
        ["git", *args], cwd=str(cwd), env=env, text=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        timeout=timeout, check=False,
    )
    if result.returncode:
        raise RuntimeError("Git operation failed: " + " ".join(args[:2]) +
                           " (exit " + str(result.returncode) + ")")
    return result.stdout.strip()


def _changed_paths(repo_dir, old_sha, new_sha, env, timeout):
    raw = subprocess.run(
        ["git", "diff", "--name-only", "-z", old_sha, new_sha],
        cwd=str(repo_dir), env=env, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, timeout=timeout, check=False,
    )
    if raw.returncode:
        raise RuntimeError("Unable to calculate changed paths")
    return sorted({item.decode("utf-8", "surrogateescape")
                   for item in raw.stdout.split(b"\0") if item})


def sync_source(source_id, *, timeout=90, env=None, max_history=100):
    """Fetch one ref, detect changed paths and persist its latest observed SHA."""
    if not isinstance(timeout, int) or timeout < 5 or timeout > 900:
        raise ValueError("timeout must be between 5 and 900 seconds")
    if not isinstance(max_history, int) or max_history < 2 or max_history > 500:
        raise ValueError("max_history must be between 2 and 500")
    source = get_source(source_id)
    if not source or not source["enabled"]:
        raise ValueError("Git source not found or disabled")

    safe_env = os.environ.copy()
    if env:
        allowed = {"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
                   "http_proxy", "https_proxy", "all_proxy", "no_proxy",
                   "SSH_AUTH_SOCK", "GIT_TERMINAL_PROMPT"}
        for key, value in env.items():
            if key not in allowed:
                raise ValueError("Unsupported Git environment variable: " + str(key))
            if not isinstance(value, str):
                raise ValueError("Git environment values must be strings")
            safe_env[key] = value
    safe_env["GIT_TERMINAL_PROMPT"] = "0"
    safe_env["GIT_CONFIG_NOSYSTEM"] = "1"

    with tempfile.TemporaryDirectory(prefix="mini-cloud-git-sync-") as temp:
        repo_dir = Path(temp) / "source.git"
        _git(["init", "--bare", str(repo_dir)], temp, safe_env, timeout)
        _git(["remote", "add", "origin", source["clone_url"]], repo_dir, safe_env, timeout)
        _git(["fetch", "--no-tags", "--depth=" + str(max_history),
              "origin", source["ref"]], repo_dir, safe_env, timeout)
        new_sha = _git(["rev-parse", "FETCH_HEAD^{commit}"], repo_dir, safe_env, timeout)
        old_sha = source["last_sha"]
        changed_paths = []
        history_rewritten = False
        initial = not old_sha

        if old_sha and old_sha != new_sha:
            present = subprocess.run(
                ["git", "cat-file", "-e", old_sha + "^{commit}"],
                cwd=str(repo_dir), env=safe_env,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=timeout, check=False,
            ).returncode == 0
            if not present:
                fetched = subprocess.run(
                    ["git", "fetch", "--no-tags", "origin", old_sha],
                    cwd=str(repo_dir), env=safe_env,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    timeout=timeout, check=False,
                )
                present = fetched.returncode == 0 and subprocess.run(
                    ["git", "cat-file", "-e", old_sha + "^{commit}"],
                    cwd=str(repo_dir), env=safe_env,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    timeout=timeout, check=False,
                ).returncode == 0
            if present:
                changed_paths = _changed_paths(repo_dir, old_sha, new_sha, safe_env, timeout)
            else:
                history_rewritten = True

        import json
        event_id = None
        with connect() as db:
            current = db.execute(
                "SELECT last_sha FROM git_sources WHERE id=?", (source_id,)
            ).fetchone()
            if not current:
                raise ValueError("Git source was removed during synchronization")
            if current["last_sha"] and current["last_sha"] != old_sha:
                raise RuntimeError("Concurrent Git synchronization detected; retry")
            if current["last_sha"] != new_sha:
                event_id = str(uuid.uuid4())
                db.execute(
                    "INSERT OR IGNORE INTO git_source_events"
                    "(id,source_id,old_sha,new_sha,changed_paths_json,history_rewritten) "
                    "VALUES(?,?,?,?,?,?)",
                    (event_id, source_id, old_sha, new_sha,
                     json.dumps(changed_paths), 1 if history_rewritten else 0),
                )
                db.execute(
                    "UPDATE git_sources SET last_sha=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",
                    (new_sha, source_id),
                )
        return {
            "source_id": source_id, "old_sha": old_sha or None, "new_sha": new_sha,
            "initial": initial, "changed": bool(old_sha and old_sha != new_sha),
            "changed_paths": changed_paths, "history_rewritten": history_rewritten,
            "event_id": event_id,
        }


def path_matches(path, include=None, exclude=None):
    """Match POSIX repository paths against include/exclude glob patterns."""
    path = str(path).replace("\\", "/").lstrip("/")
    includes = include or ["**"]
    excludes = exclude or []

    def matches(pattern):
        pattern = str(pattern).replace("\\", "/").lstrip("/")
        return fnmatch.fnmatchcase(path, pattern) or (
            pattern.startswith("**/") and fnmatch.fnmatchcase(path, pattern[3:])
        )

    return any(matches(pattern) for pattern in includes) and not any(
        matches(pattern) for pattern in excludes
    )


def matching_paths(paths, include=None, exclude=None):
    return [path for path in paths if path_matches(path, include, exclude)]


def list_events(source_id, limit=50):
    import json
    if not isinstance(limit, int) or limit < 1 or limit > 500:
        raise ValueError("limit must be between 1 and 500")
    with connect() as db:
        rows = db.execute(
            "SELECT id,source_id,old_sha,new_sha,changed_paths_json,"
            "history_rewritten,created_at FROM git_source_events "
            "WHERE source_id=? ORDER BY created_at DESC LIMIT ?",
            (source_id, limit),
        ).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        item["changed_paths"] = json.loads(item.pop("changed_paths_json") or "[]")
        item["history_rewritten"] = bool(item["history_rewritten"])
        result.append(item)
    return result
