"""Provider-neutral artifact metadata with a local filesystem backend.

The API is designed so an S3-compatible backend can be added without changing
workflow/build callers. Artifacts are addressed by opaque IDs, not user paths.
"""
import hashlib
import json
import os
import re
import shutil
import uuid
from pathlib import Path

from .store import connect


def _root():
    root = Path(os.environ.get(
        "MINICLOUD_ARTIFACTS_ROOT", "/opt/apps/server-dashboard/artifacts"
    )).resolve()
    root.mkdir(parents=True, exist_ok=True)
    return root


def initialize():
    with connect() as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS artifacts (
          id TEXT PRIMARY KEY, filename TEXT NOT NULL, content_type TEXT NOT NULL,
          size_bytes INTEGER NOT NULL, sha256 TEXT NOT NULL, storage_key TEXT NOT NULL,
          metadata_json TEXT NOT NULL DEFAULT '{}', owner TEXT NOT NULL DEFAULT '',
          created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_artifacts_created ON artifacts(created_at DESC);
        """)


def _filename(value):
    name = Path(str(value or "artifact.bin")).name
    name = re.sub(r"[^A-Za-z0-9._-]", "_", name).strip("._")
    if not name:
        name = "artifact.bin"
    return name[:180]


def _metadata(value):
    if value is None:
        return {}
    if not isinstance(value, dict) or len(value) > 50:
        raise ValueError("metadata must be an object with at most 50 fields")
    # JSON roundtrip rejects non-serializable values and ensures a detached copy.
    encoded = json.dumps(value, ensure_ascii=False)
    if len(encoded) > 32768:
        raise ValueError("metadata is too large")
    return json.loads(encoded)


def put_bytes(filename, data, *, content_type="application/octet-stream",
              metadata=None, owner="", max_bytes=1024 * 1024 * 1024):
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise ValueError("data must be bytes")
    raw = bytes(data)
    if len(raw) > max_bytes:
        raise ValueError("Artifact exceeds configured size limit")
    artifact_id = str(uuid.uuid4())
    safe_name = _filename(filename)
    storage_key = artifact_id[:2] + "/" + artifact_id
    target = _root() / storage_key
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_suffix(".tmp")
    digest = hashlib.sha256(raw).hexdigest()
    try:
        with open(temp, "xb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, target)
        os.chmod(target, 0o600)
        with connect() as db:
            db.execute(
                "INSERT INTO artifacts(id,filename,content_type,size_bytes,sha256,"
                "storage_key,metadata_json,owner) VALUES(?,?,?,?,?,?,?,?)",
                (artifact_id, safe_name, str(content_type)[:200], len(raw), digest,
                 storage_key, json.dumps(_metadata(metadata), ensure_ascii=False), str(owner)[:120]),
            )
    except Exception:
        try:
            temp.unlink(missing_ok=True)
            target.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return get_artifact(artifact_id)


def put_file(path, filename=None, *, content_type="application/octet-stream",
             metadata=None, owner="", max_bytes=1024 * 1024 * 1024):
    source = Path(path)
    if not source.is_file():
        raise ValueError("Artifact source file does not exist")
    size = source.stat().st_size
    if size > max_bytes:
        raise ValueError("Artifact exceeds configured size limit")
    # Stream to a temporary artifact, then register only after checksum completion.
    artifact_id = str(uuid.uuid4())
    safe_name = _filename(filename or source.name)
    storage_key = artifact_id[:2] + "/" + artifact_id
    target = _root() / storage_key
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_suffix(".tmp")
    digest = hashlib.sha256()
    copied = 0
    try:
        with open(source, "rb") as src, open(temp, "xb") as dst:
            while True:
                chunk = src.read(1024 * 1024)
                if not chunk:
                    break
                copied += len(chunk)
                if copied > max_bytes:
                    raise ValueError("Artifact exceeds configured size limit")
                digest.update(chunk)
                dst.write(chunk)
            dst.flush()
            os.fsync(dst.fileno())
        os.replace(temp, target)
        os.chmod(target, 0o600)
        with connect() as db:
            db.execute(
                "INSERT INTO artifacts(id,filename,content_type,size_bytes,sha256,"
                "storage_key,metadata_json,owner) VALUES(?,?,?,?,?,?,?,?)",
                (artifact_id, safe_name, str(content_type)[:200], copied, digest.hexdigest(),
                 storage_key, json.dumps(_metadata(metadata), ensure_ascii=False), str(owner)[:120]),
            )
    except Exception:
        temp.unlink(missing_ok=True)
        target.unlink(missing_ok=True)
        raise
    return get_artifact(artifact_id)


def get_artifact(artifact_id):
    with connect() as db:
        row = db.execute(
            "SELECT id,filename,content_type,size_bytes,sha256,storage_key,"
            "metadata_json,owner,created_at FROM artifacts WHERE id=?",
            (artifact_id,),
        ).fetchone()
    if not row:
        return None
    item = dict(row)
    item["metadata"] = json.loads(item.pop("metadata_json") or "{}")
    item.pop("storage_key", None)
    return item


def read_bytes(artifact_id, *, owner=None):
    with connect() as db:
        row = db.execute(
            "SELECT storage_key,owner FROM artifacts WHERE id=?", (artifact_id,)
        ).fetchone()
    if not row:
        raise ValueError("Artifact not found")
    if owner is not None and row["owner"] != owner:
        raise PermissionError("Artifact access denied")
    path = (_root() / row["storage_key"]).resolve()
    if _root() not in path.parents or not path.is_file():
        raise RuntimeError("Artifact storage object is missing")
    return path.read_bytes()


def list_artifacts(*, owner=None, limit=100):
    if not isinstance(limit, int) or limit < 1 or limit > 500:
        raise ValueError("limit must be between 1 and 500")
    with connect() as db:
        if owner is None:
            rows = db.execute(
                "SELECT id,filename,content_type,size_bytes,sha256,metadata_json,owner,created_at "
                "FROM artifacts ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
        else:
            rows = db.execute(
                "SELECT id,filename,content_type,size_bytes,sha256,metadata_json,owner,created_at "
                "FROM artifacts WHERE owner=? ORDER BY created_at DESC LIMIT ?",
                (owner, limit),
            ).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        item["metadata"] = json.loads(item.pop("metadata_json") or "{}")
        result.append(item)
    return result


def delete_artifact(artifact_id, *, owner=None):
    with connect() as db:
        row = db.execute(
            "SELECT storage_key,owner FROM artifacts WHERE id=?", (artifact_id,)
        ).fetchone()
        if not row:
            return False
        if owner is not None and row["owner"] != owner:
            raise PermissionError("Artifact access denied")
        db.execute("DELETE FROM artifacts WHERE id=?", (artifact_id,))
    path = (_root() / row["storage_key"]).resolve()
    if _root() in path.parents:
        path.unlink(missing_ok=True)
    return True
