"""ActionAsService: validated, persistent action registry and invocation facade."""
import json
import re
import uuid
from .store import connect, encode, decode, initialize as initialize_store
from . import functions

def initialize(): initialize_store()

def register(name, handler, description="", config=None, input_schema=None):
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{1,79}", name): raise ValueError("Invalid action name")
    if handler not in {"echo","function"}: raise ValueError("Supported handlers: echo, function")
    config = config or {}; input_schema = input_schema or {"type":"object"}
    if handler == "function" and not config.get("function_id"): raise ValueError("function_id is required for function handler")
    aid = str(uuid.uuid4())
    with connect() as db:
        db.execute("INSERT INTO actions(id,name,description,handler,config_json,input_schema_json) VALUES(?,?,?,?,?,?)",
                   (aid,name,description,handler,encode(config),encode(input_schema)))
    return get(aid)

def get(action_id):
    with connect() as db: row = db.execute("SELECT * FROM actions WHERE id=?", (action_id,)).fetchone()
    if not row: return None
    item = dict(row); item["config"] = decode(item.pop("config_json")); item["input_schema"] = decode(item.pop("input_schema_json"))
    return item

def list_actions():
    with connect() as db: ids = [r[0] for r in db.execute("SELECT id FROM actions ORDER BY created_at DESC")]
    return [get(i) for i in ids]

def set_enabled(action_id, enabled):
    with connect() as db: cur = db.execute("UPDATE actions SET enabled=?,updated_at=CURRENT_TIMESTAMP WHERE id=?", (1 if enabled else 0,action_id))
    return cur.rowcount == 1

def _validate(payload, schema):
    if schema.get("type") == "object" and not isinstance(payload,dict): raise ValueError("Action input must be an object")
    required = schema.get("required",[])
    missing = [key for key in required if key not in payload]
    if missing: raise ValueError("Missing required input: " + ", ".join(missing))
    if schema.get("additionalProperties") is False:
        allowed = set(schema.get("properties",{}))
        extra = set(payload)-allowed
        if extra: raise ValueError("Unexpected input fields: " + ", ".join(sorted(extra)))

def invoke(action_id, payload=None):
    action = get(action_id)
    if not action or not action["enabled"]: raise ValueError("Action not found or disabled")
    payload = payload or {}; _validate(payload, action["input_schema"])
    if action["handler"] == "echo": return {"action_id":action_id,"result":payload}
    if action["handler"] == "function": return functions.invoke(action["config"]["function_id"],payload)
    raise RuntimeError("No handler adapter configured")
