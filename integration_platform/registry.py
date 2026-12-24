"""SQLite-backed Tool and Capability Registry.

The registry stores integration metadata only. Credentials must remain in the
existing encrypted credential store and are referenced by opaque IDs.
"""
import json
import re
import time
from urllib.parse import urlparse

from service_modules.store import connect

TOOL_ID = re.compile(r"^[a-z][a-z0-9._-]{1,79}$")
CAPABILITY_ID = re.compile(r"^[a-z][a-z0-9._-]{1,119}$")
INTEGRATION_MODES = {"api", "api_ui", "proxy", "cli"}
TOOL_STATES = {"available", "installing", "healthy", "degraded", "unavailable", "updating", "disabled"}
OPERATIONS = {"read", "write", "destructive"}


class ManifestError(ValueError):
    """Raised when an integration manifest is invalid."""


def _is_mapping(value):
    return isinstance(value, dict)


def validate_manifest(manifest):
    if not _is_mapping(manifest):
        raise ManifestError("Manifest must be a JSON object")

    required = ("schemaVersion", "id", "name", "category", "integrationMode", "capabilities")
    missing = [key for key in required if key not in manifest]
    if missing:
        raise ManifestError("Missing required fields: " + ", ".join(missing))

    if manifest["schemaVersion"] != "1.0":
        raise ManifestError("Unsupported schemaVersion; expected 1.0")
    if not isinstance(manifest["id"], str) or not TOOL_ID.fullmatch(manifest["id"]):
        raise ManifestError("id must be 2-80 lowercase characters using letters, digits, dot, underscore or hyphen")
    for field in ("name", "category"):
        if not isinstance(manifest[field], str) or not manifest[field].strip() or len(manifest[field]) > 120:
            raise ManifestError(f"{field} must be a non-empty string of at most 120 characters")
    if manifest["integrationMode"] not in INTEGRATION_MODES:
        raise ManifestError("integrationMode must be one of: " + ", ".join(sorted(INTEGRATION_MODES)))

    adapter = manifest.get("adapter")
    if manifest["integrationMode"] in {"api", "api_ui", "cli"}:
        if not _is_mapping(adapter) or not isinstance(adapter.get("id"), str) or not adapter["id"].strip():
            raise ManifestError("adapter.id is required for API and CLI integration modes")

    endpoints = manifest.get("endpoints", {})
    if not _is_mapping(endpoints):
        raise ManifestError("endpoints must be an object")
    for kind, endpoint in endpoints.items():
        if kind not in {"api", "ui", "health", "webhook"}:
            raise ManifestError(f"Unsupported endpoint kind: {kind}")
        if not isinstance(endpoint, str):
            raise ManifestError(f"endpoints.{kind} must be a URL string")
        parsed = urlparse(endpoint)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
            raise ManifestError(f"endpoints.{kind} must be an absolute HTTP(S) URL without embedded credentials")

    capabilities = manifest["capabilities"]
    if not isinstance(capabilities, list):
        raise ManifestError("capabilities must be an array")
    seen = set()
    for item in capabilities:
        if not _is_mapping(item):
            raise ManifestError("Each capability must be an object")
        cid = item.get("id")
        if not isinstance(cid, str) or not CAPABILITY_ID.fullmatch(cid):
            raise ManifestError("Each capability needs a valid id")
        if cid in seen:
            raise ManifestError(f"Duplicate capability id: {cid}")
        seen.add(cid)
        if not isinstance(item.get("operation"), str) or item["operation"] not in OPERATIONS:
            raise ManifestError(f"Capability {cid} operation must be read, write or destructive")
        if not isinstance(item.get("permission"), str) or not item["permission"].strip():
            raise ManifestError(f"Capability {cid} requires a permission")
        schema = item.get("inputSchema", {"type": "object"})
        if not _is_mapping(schema) or schema.get("type", "object") not in {"object", "array", "string", "number", "integer", "boolean"}:
            raise ManifestError(f"Capability {cid} has an invalid inputSchema")
    return manifest


def initialize():
    with connect() as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS registered_tools (
          id TEXT PRIMARY KEY,
          name TEXT NOT NULL,
          category TEXT NOT NULL,
          integration_mode TEXT NOT NULL,
          lifecycle_state TEXT NOT NULL DEFAULT 'available',
          manifest_json TEXT NOT NULL,
          created_at INTEGER NOT NULL,
          updated_at INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_registered_tools_state
          ON registered_tools(lifecycle_state, category);
        """)


def register(manifest):
    validate_manifest(manifest)
    now = int(time.time())
    tool_id = manifest["id"]
    payload = json.dumps(manifest, ensure_ascii=False, separators=(",", ":"))
    with connect() as db:
        existing = db.execute("SELECT created_at,lifecycle_state FROM registered_tools WHERE id=?", (tool_id,)).fetchone()
        created_at = existing["created_at"] if existing else now
        state = existing["lifecycle_state"] if existing else "available"
        db.execute("""
          INSERT INTO registered_tools(id,name,category,integration_mode,lifecycle_state,manifest_json,created_at,updated_at)
          VALUES(?,?,?,?,?,?,?,?)
          ON CONFLICT(id) DO UPDATE SET
            name=excluded.name,
            category=excluded.category,
            integration_mode=excluded.integration_mode,
            manifest_json=excluded.manifest_json,
            updated_at=excluded.updated_at
        """, (tool_id, manifest["name"], manifest["category"], manifest["integrationMode"], state, payload, created_at, now))
    return get(tool_id)


def get(tool_id):
    with connect() as db:
        row = db.execute("SELECT * FROM registered_tools WHERE id=?", (tool_id,)).fetchone()
    if not row:
        return None
    item = dict(row)
    item["manifest"] = json.loads(item.pop("manifest_json"))
    return item


def list_tools(category=None, state=None):
    query = "SELECT id FROM registered_tools WHERE 1=1"
    params = []
    if category:
        query += " AND category=?"
        params.append(category)
    if state:
        query += " AND lifecycle_state=?"
        params.append(state)
    query += " ORDER BY category,name"
    with connect() as db:
        ids = [row["id"] for row in db.execute(query, params).fetchall()]
    return [get(tool_id) for tool_id in ids]


def list_capabilities(tool_id):
    tool = get(tool_id)
    if not tool:
        return None
    return tool["manifest"].get("capabilities", [])


def set_state(tool_id, state):
    if state not in TOOL_STATES:
        raise ValueError("Invalid tool lifecycle state")
    with connect() as db:
        cur = db.execute("UPDATE registered_tools SET lifecycle_state=?,updated_at=? WHERE id=?",
                         (state, int(time.time()), tool_id))
    return cur.rowcount == 1


def remove(tool_id):
    """Remove registry metadata only; never uninstall or mutate the upstream tool."""
    with connect() as db:
        cur = db.execute("DELETE FROM registered_tools WHERE id=?", (tool_id,))
    return cur.rowcount == 1
