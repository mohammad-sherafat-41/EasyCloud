"""SQLite-backed dashboard identity, sessions, RBAC and audit helpers."""
import hashlib
import hmac
import os
import re
import secrets
import sqlite3
import time
from pathlib import Path

DB_PATH = Path(os.environ.get("DASHBOARD_DB_PATH", "/opt/apps/server-dashboard/dashboard.sqlite3"))
SESSION_TTL = int(os.environ.get("DASHBOARD_SESSION_TTL", "43200"))
ITERATIONS = 310000
ROLES = {
    "admin": {"read", "projects:write", "services:write", "deploy", "artifacts:write", "settings:write", "users:write"},
    "operator": {"read", "projects:write", "services:write", "deploy", "artifacts:write"},
    "viewer": {"read"},
}

def connect():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(DB_PATH, timeout=10)
    try: os.chmod(DB_PATH, 0o600)
    except OSError: pass
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA journal_mode=WAL")
    return db

def _password_hash(password, salt=None):
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, ITERATIONS)
    return salt.hex() + "$" + digest.hex()

def _verify_password(password, encoded):
    try:
        salt_hex, digest_hex = encoded.split("$", 1)
        actual = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt_hex), ITERATIONS).hex()
        return hmac.compare_digest(actual, digest_hex)
    except (ValueError, TypeError):
        return False

def initialize():
    with connect() as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS users (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          username TEXT NOT NULL UNIQUE COLLATE NOCASE,
          display_name TEXT NOT NULL DEFAULT '',
          password_hash TEXT NOT NULL,
          role TEXT NOT NULL CHECK(role IN ('admin','operator','viewer')),
          is_active INTEGER NOT NULL DEFAULT 1,
          email TEXT NOT NULL DEFAULT '',
          mobile TEXT NOT NULL DEFAULT '',
          status TEXT NOT NULL DEFAULT 'active',
          created_at INTEGER NOT NULL,
          updated_at INTEGER NOT NULL,
          last_login_at INTEGER
        );
        CREATE TABLE IF NOT EXISTS tenants (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          name TEXT NOT NULL UNIQUE,
          slug TEXT NOT NULL UNIQUE,
          created_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS user_tenants (
          username TEXT NOT NULL,
          tenant_id INTEGER NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
          PRIMARY KEY (username, tenant_id)
        );
        CREATE TABLE IF NOT EXISTS sessions (
          token_hash TEXT PRIMARY KEY,
          user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
          created_at INTEGER NOT NULL,
          expires_at INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_sessions_expiry ON sessions(expires_at);
        CREATE TABLE IF NOT EXISTS audit_events (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
          username TEXT NOT NULL,
          action TEXT NOT NULL,
          target TEXT NOT NULL DEFAULT '',
          remote_ip TEXT NOT NULL DEFAULT '',
          created_at INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_audit_created ON audit_events(created_at DESC);
        """)
        for col in ("email TEXT NOT NULL DEFAULT ''", "mobile TEXT NOT NULL DEFAULT ''", "status TEXT NOT NULL DEFAULT 'active'"):
            try:
                db.execute(f"ALTER TABLE users ADD COLUMN {col}")
            except sqlite3.OperationalError:
                pass
        now_init = int(time.time())
        db.execute("INSERT OR IGNORE INTO tenants(id,name,slug,created_at) VALUES(1,'Default Tenant','default',?)", (now_init,))
        db.execute("DELETE FROM sessions WHERE expires_at < ?", (now_init,))
        count = db.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        username = os.environ.get("DASHBOARD_ADMIN_USERNAME", "").strip()
        password = os.environ.get("DASHBOARD_ADMIN_PASSWORD", "")
        if count == 0 and username and password:
            now = int(time.time())
            db.execute(
                "INSERT INTO users(username,display_name,password_hash,role,is_active,status,created_at,updated_at) VALUES(?,?,?,?,1,'active',?,?)",
                (username, os.environ.get("DASHBOARD_ADMIN_DISPLAY_NAME", "Administrator"), _password_hash(password), "admin", now, now),
            )
            db.execute("INSERT OR IGNORE INTO user_tenants(username,tenant_id) VALUES(?,1)", (username,))

def create_session(username, password):
    now = int(time.time())
    with connect() as db:
        user = db.execute("SELECT * FROM users WHERE username=? COLLATE NOCASE", (username.strip(),)).fetchone()
        if not user or not user["is_active"] or not _verify_password(password, user["password_hash"]):
            return None
        raw = secrets.token_urlsafe(48)
        token_hash = hashlib.sha256(raw.encode()).hexdigest()
        db.execute("INSERT INTO sessions(token_hash,user_id,created_at,expires_at) VALUES(?,?,?,?)",
                   (token_hash, user["id"], now, now + SESSION_TTL))
        db.execute("UPDATE users SET last_login_at=?,updated_at=? WHERE id=?", (now, now, user["id"]))
        return raw, public_user(user), now + SESSION_TTL

def get_session(raw):
    if not raw:
        return None
    token_hash = hashlib.sha256(raw.encode()).hexdigest()
    now = int(time.time())
    with connect() as db:
        row = db.execute("""SELECT u.* FROM sessions s JOIN users u ON u.id=s.user_id
                            WHERE s.token_hash=? AND s.expires_at>? AND u.is_active=1""",
                         (token_hash, now)).fetchone()
        return public_user(row) if row else None

def revoke_session(raw):
    if raw:
        with connect() as db:
            db.execute("DELETE FROM sessions WHERE token_hash=?", (hashlib.sha256(raw.encode()).hexdigest(),))

def get_user_by_username(username):
    if not username:
        return None
    with connect() as db:
        row = db.execute("SELECT * FROM users WHERE username=? COLLATE NOCASE AND is_active=1", (username.strip(),)).fetchone()
        return public_user(row) if row else None

def public_user(row):
    if not row:
        return None
    keys = set(row.keys())
    return {"id": row["id"], "username": row["username"], "display_name": row["display_name"],
            "email": row["email"] if "email" in keys else "",
            "mobile": row["mobile"] if "mobile" in keys else "",
            "status": (row["status"] if "status" in keys and row["status"] else ("active" if row["is_active"] else "pending")),
            "role": row["role"], "is_active": bool(row["is_active"]),
            "created_at": row["created_at"], "last_login_at": row["last_login_at"]}

def register_pending_user(username, email, mobile, password, display_name=""):
    username = str(username or "").strip()
    email = str(email or "").strip()
    mobile = str(mobile or "").strip()
    digits = re.sub(r"\D", "", mobile)
    if not username or len(username) > 80 or len(password) < 12:
        raise ValueError("Username is required and password must be at least 12 characters")
    if not email or "@" not in email or "." not in email.split("@")[-1]:
        raise ValueError("Valid email is required")
    if len(digits) < 8 or len(digits) > 15:
        raise ValueError("Valid mobile number is required (8-15 digits)")
    now = int(time.time())
    with connect() as db:
        cur = db.execute(
            """INSERT INTO users(username,display_name,email,mobile,password_hash,role,is_active,status,created_at,updated_at)
               VALUES(?,?,?,?,?,'viewer',0,'pending',?,?)""",
            (username, display_name.strip(), email, mobile, _password_hash(password), now, now),
        )
        return public_user(db.execute("SELECT * FROM users WHERE id=?", (cur.lastrowid,)).fetchone())

def approve_user(user_id, action="approve", role=None):
    action = str(action or "approve").strip().lower()
    if action not in ("approve", "reject"):
        raise ValueError("Action must be approve or reject")
    if role is not None and role not in ROLES:
        raise ValueError("Invalid role")
    now = int(time.time())
    with connect() as db:
        row = db.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        if not row:
            return False
        if action == "approve":
            new_role = role if role is not None else row["role"]
            db.execute("UPDATE users SET role=?,is_active=1,status='active',updated_at=? WHERE id=?", (new_role, now, user_id))
        else:
            db.execute("UPDATE users SET is_active=0,status='rejected',updated_at=? WHERE id=?", (now, user_id))
            db.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))
        return True

def list_tenants():
    with connect() as db:
        rows = [dict(r) for r in db.execute("SELECT id,name,slug,created_at FROM tenants ORDER BY id")]
        for r in rows:
            users = db.execute("SELECT username FROM user_tenants WHERE tenant_id=? ORDER BY username", (r["id"],)).fetchall()
            r["users"] = [u[0] for u in users]
        return rows

def create_tenant(name, slug=None):
    name = str(name or "").strip()
    if not name:
        raise ValueError("Tenant name is required")
    slug_val = re.sub(r"[^a-z0-9-]+", "-", str(slug or name).strip().lower()).strip("-") or "tenant"
    now = int(time.time())
    with connect() as db:
        cur = db.execute("INSERT INTO tenants(name,slug,created_at) VALUES(?,?,?)", (name, slug_val, now))
        row = db.execute("SELECT id,name,slug,created_at FROM tenants WHERE id=?", (cur.lastrowid,)).fetchone()
        out = dict(row)
        out["users"] = []
        return out

def delete_tenant(tenant_id):
    tid = int(tenant_id)
    if tid <= 1:
        raise ValueError("Cannot delete default tenant")
    with connect() as db:
        cur = db.execute("DELETE FROM tenants WHERE id=?", (tid,))
        return cur.rowcount > 0

def assign_user_tenant(username, tenant_id, action="add"):
    username = str(username or "").strip()
    tid = int(tenant_id)
    if not username:
        raise ValueError("Username is required")
    with connect() as db:
        if action == "remove":
            db.execute("DELETE FROM user_tenants WHERE username=? AND tenant_id=?", (username, tid))
        else:
            db.execute("INSERT OR IGNORE INTO user_tenants(username,tenant_id) VALUES(?,?)", (username, tid))
        return True

def list_users():
    with connect() as db:
        return [public_user(r) for r in db.execute("SELECT * FROM users ORDER BY id")]

def create_user(username, password, role, display_name=""):
    username = username.strip()
    if not username or len(username) > 80 or len(password) < 12 or role not in ROLES:
        raise ValueError("Username is required, password must be at least 12 characters, and role must be valid")
    now = int(time.time())
    with connect() as db:
        cur = db.execute("""INSERT INTO users(username,display_name,password_hash,role,is_active,created_at,updated_at)
                            VALUES(?,?,?,?,1,?,?)""",
                         (username, display_name.strip(), _password_hash(password), role, now, now))
        return public_user(db.execute("SELECT * FROM users WHERE id=?", (cur.lastrowid,)).fetchone())

def update_user(user_id, role=None, is_active=None, password=None, display_name=None):
    with connect() as db:
        row = db.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        if not row:
            return False
        new_role = role if role is not None else row["role"]
        if new_role not in ROLES:
            raise ValueError("Invalid role")
        active = int(bool(is_active)) if is_active is not None else row["is_active"]
        name = display_name.strip() if display_name is not None else row["display_name"]
        now = int(time.time())
        if password is not None:
            if len(password) < 12:
                raise ValueError("Password must be at least 12 characters")
            db.execute("UPDATE users SET password_hash=? WHERE id=?", (_password_hash(password), user_id))
            db.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))
        db.execute("UPDATE users SET role=?,is_active=?,display_name=?,updated_at=? WHERE id=?",
                   (new_role, active, name, now, user_id))
        if not active:
            db.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))
        return True

def audit(user, action, target="", remote_ip=""):
    with connect() as db:
        db.execute("INSERT INTO audit_events(user_id,username,action,target,remote_ip,created_at) VALUES(?,?,?,?,?,?)",
                   (user.get("id") if user else None, user.get("username", "anonymous") if user else "anonymous",
                    action, target, remote_ip, int(time.time())))

def list_audit(limit=100):
    with connect() as db:
        rows = db.execute("""SELECT username,action,target,remote_ip,created_at FROM audit_events
                             ORDER BY id DESC LIMIT ?""", (max(1, min(int(limit), 500)),)).fetchall()
        return [dict(r) for r in rows]

def can(user, permission):
    return bool(user and permission in ROLES.get(user.get("role"), set()))
