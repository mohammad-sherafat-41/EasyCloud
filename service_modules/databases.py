"""DbAsService: provider/capability registry with a working SQLite adapter."""
import os
import re
import sqlite3
import uuid
from pathlib import Path
from .store import connect, initialize as initialize_store, encode, decode

PROVIDERS = {
 "sqlite":{"status":"available","capabilities":["sql","transactions","schema","local-file"]},
 "postgresql":{"status":"adapter-required","capabilities":["sql","transactions","schema","pooling"]},
 "mysql":{"status":"adapter-required","capabilities":["sql","transactions","schema","pooling"]},
 "redis":{"status":"adapter-required","capabilities":["key-value","ttl","streams"]},
 "elasticsearch":{"status":"adapter-required","capabilities":["search","index","bulk"]},
 "mongodb":{"status":"adapter-required","capabilities":["document","aggregation","indexes"]},
}
DB_ROOT = Path(os.environ.get("SERVICE_DATABASE_ROOT","/opt/apps/server-dashboard/data")).resolve()

def initialize(): initialize_store(); DB_ROOT.mkdir(parents=True,exist_ok=True)

def register(name, provider, config):
    provider=provider.lower()
    if provider not in PROVIDERS: raise ValueError("Unsupported provider")
    if provider != "sqlite": raise NotImplementedError(f"{provider} connector is declared but not implemented yet")
    filename=config.get("filename",name+".sqlite3")
    if not re.fullmatch(r"[a-zA-Z0-9._-]{1,100}",filename): raise ValueError("Invalid SQLite filename")
    path=(DB_ROOT/filename).resolve()
    if DB_ROOT not in path.parents: raise ValueError("Database path escapes SERVICE_DATABASE_ROOT")
    did=str(uuid.uuid4())
    # Create the empty database file before the first read/write-mode connection.
    sqlite3.connect(path).close()
    try: os.chmod(path,0o600)
    except OSError: pass
    with connect() as db: db.execute("INSERT INTO db_connections(id,name,provider,config_json) VALUES(?,?,?,?)",(did,name,provider,encode({"filename":filename})))
    return {"id":did,"name":name,"provider":provider,"capabilities":PROVIDERS[provider]["capabilities"]}

def list_connections():
    with connect() as db: rows=db.execute("SELECT id,name,provider,enabled,created_at FROM db_connections ORDER BY created_at DESC").fetchall()
    return [dict(r)|{"capabilities":PROVIDERS[r["provider"]]["capabilities"],"adapter_status":PROVIDERS[r["provider"]]["status"]} for r in rows]

def query(connection_id, sql, params=None, allow_write=False):
    with connect() as db: row=db.execute("SELECT * FROM db_connections WHERE id=? AND enabled=1",(connection_id,)).fetchone()
    if not row: raise ValueError("Database connection not found or disabled")
    cfg=decode(row["config_json"]); path=(DB_ROOT/cfg["filename"]).resolve()
    if DB_ROOT not in path.parents: raise ValueError("Invalid database path")
    statement=sql.strip()
    if not statement: raise ValueError("SQL is required")
    first=statement.split(None,1)[0].upper()
    if first not in ({"SELECT","WITH"} if not allow_write else {"SELECT","WITH","INSERT","UPDATE","DELETE","CREATE","ALTER","DROP","REPLACE"}):
        raise PermissionError("Statement type is not permitted")
    if ";" in statement.rstrip(";"): raise ValueError("Only one SQL statement is allowed")
    # Open read-only unless the caller has explicitly granted write access. SQLite's
    # read-only URI mode prevents mutating CTEs and PRAGMA side effects from bypassing
    # the statement allow-list.
    uri = path.as_uri() + ("?mode=rw" if allow_write else "?mode=ro")
    conn=sqlite3.connect(uri,uri=True,timeout=10); conn.row_factory=sqlite3.Row
    try:
        cur=conn.execute(statement,params or [])
        rows=[dict(r) for r in cur.fetchmany(500)] if cur.description else []
        if allow_write: conn.commit()
        return {"rows":rows,"row_count":len(rows),"columns":[c[0] for c in cur.description] if cur.description else []}
    finally: conn.close()
