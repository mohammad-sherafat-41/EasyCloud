"""Encrypted provider credentials and declarative GitHub/GitLab action runners."""
import base64, json, os, re, secrets, sqlite3, time, urllib.parse, urllib.request
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from auth_db import connect

def _cipher():
    raw=os.environ.get("DASHBOARD_SECRET_KEY","")
    if not raw: raise RuntimeError("DASHBOARD_SECRET_KEY is required for integrations")
    try: key=base64.urlsafe_b64decode(raw + "="*((4-len(raw)%4)%4))
    except Exception as exc: raise RuntimeError("DASHBOARD_SECRET_KEY must be URL-safe base64") from exc
    if len(key)!=32: raise RuntimeError("DASHBOARD_SECRET_KEY must decode to exactly 32 bytes")
    return AESGCM(key)

def _integration_aad() -> bytes:
    return (os.environ.get("EASYCLOUD_INTEGRATION_AAD", "easycloud-integration-v1").strip() or "easycloud-integration-v1").encode("utf-8")

def _legacy_integration_aads() -> list[bytes]:
    raw = os.environ.get("EASYCLOUD_LEGACY_INTEGRATION_AAD", "")
    return [item.strip().encode("utf-8") for item in raw.split(",") if item.strip()]

def _user_agent() -> str:
    return os.environ.get("EASYCLOUD_USER_AGENT", "easycloud-dashboard").strip() or "easycloud-dashboard"

def _seal(value):
    nonce=secrets.token_bytes(12)
    return base64.urlsafe_b64encode(nonce+_cipher().encrypt(nonce,value.encode(),_integration_aad())).decode()

def _open(value):
    raw=base64.urlsafe_b64decode(value.encode())
    cipher=_cipher()
    aads=[_integration_aad()] + [aad for aad in _legacy_integration_aads() if aad != _integration_aad()]
    last_exc=None
    for aad in aads:
        try:
            return cipher.decrypt(raw[:12],raw[12:],aad).decode()
        except Exception as exc:
            last_exc=exc
    raise last_exc

def initialize():
    with connect() as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS integrations(
          id INTEGER PRIMARY KEY AUTOINCREMENT, provider TEXT NOT NULL CHECK(provider IN ('github','gitlab')),
          name TEXT NOT NULL, base_url TEXT NOT NULL, token_ciphertext TEXT NOT NULL,
          created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS action_runners(
          id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
          integration_id INTEGER NOT NULL REFERENCES integrations(id) ON DELETE CASCADE,
          repo TEXT NOT NULL, workflow TEXT NOT NULL DEFAULT '', ref TEXT NOT NULL DEFAULT 'main',
          created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL
        );
        """)
        db.execute("PRAGMA foreign_keys=ON")

def _request(url, token, provider, method="GET", body=None):
    headers={"Accept":"application/vnd.github+json","User-Agent":_user_agent()}
    if provider=="github": headers["Authorization"]="Bearer "+token
    else: headers["PRIVATE-TOKEN"]=token
    data=json.dumps(body).encode() if body is not None else None
    if data is not None: headers["Content-Type"]="application/json"
    req=urllib.request.Request(url,data=data,headers=headers,method=method)
    with urllib.request.urlopen(req,timeout=15) as response:
        payload=response.read(1024*1024).decode()
        return response.status, json.loads(payload) if payload else {}

def verify(provider, token, base_url):
    if provider=="github":
        status,data=_request("https://api.github.com/user",token,provider)
        return str(data.get("login","")), "https://api.github.com"
    if provider=="gitlab":
        if not base_url.startswith("https://"): raise ValueError("GitLab base URL must use HTTPS")
        root=base_url.rstrip("/")
        status,data=_request(root+"/api/v4/user",token,provider)
        return str(data.get("username","")), root
    raise ValueError("Unsupported provider")

def add_integration(provider,name,token,base_url=""):
    provider=provider.lower().strip(); name=name.strip()
    if not name or len(name)>100 or not token or len(token)>4096: raise ValueError("Name and valid token are required")
    if provider=="github": base_url="https://api.github.com"
    elif provider=="gitlab": base_url=(base_url or "https://gitlab.com").rstrip("/")
    else: raise ValueError("Provider must be github or gitlab")
    account, normalized=verify(provider,token,base_url)
    now=int(time.time())
    with connect() as db:
        cur=db.execute("INSERT INTO integrations(provider,name,base_url,token_ciphertext,created_at,updated_at) VALUES(?,?,?,?,?,?)",(provider,name,normalized,_seal(token),now,now))
        return {"id":cur.lastrowid,"provider":provider,"name":name,"account":account,"base_url":normalized,"created_at":now}

def list_integrations():
    with connect() as db:
        return [{"id":r["id"],"provider":r["provider"],"name":r["name"],"base_url":r["base_url"],"created_at":r["created_at"]} for r in db.execute("SELECT * FROM integrations ORDER BY id DESC")]

def remove_integration(integration_id):
    with connect() as db:
        cur=db.execute("DELETE FROM integrations WHERE id=?",(integration_id,))
        return cur.rowcount>0

def _integration(integration_id):
    with connect() as db:
        r=db.execute("SELECT * FROM integrations WHERE id=?",(integration_id,)).fetchone()
        if not r: return None
        return dict(r)

def add_runner(name,integration_id,repo,workflow,ref):
    name=name.strip(); repo=repo.strip(); workflow=workflow.strip(); ref=ref.strip()
    if not name or len(name)>100 or not repo or len(repo)>255 or not ref or len(ref)>200: raise ValueError("Runner name, repository/project and ref are required")
    integ=_integration(int(integration_id))
    if not integ: raise ValueError("Integration not found")
    if integ["provider"]=="github":
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+",repo): raise ValueError("GitHub repository must be owner/repository")
        if not workflow or "/" in workflow and ".." in workflow: raise ValueError("A workflow filename or workflow ID is required")
    else:
        if not workflow: workflow="pipeline"
    now=int(time.time())
    with connect() as db:
        cur=db.execute("INSERT INTO action_runners(name,integration_id,repo,workflow,ref,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",(name,int(integration_id),repo,workflow,ref,now,now))
        return {"id":cur.lastrowid,"name":name,"integration_id":int(integration_id),"repo":repo,"workflow":workflow,"ref":ref,"provider":integ["provider"]}

def list_runners():
    with connect() as db:
        rows=db.execute("""SELECT r.*,i.provider,i.name AS integration_name FROM action_runners r JOIN integrations i ON i.id=r.integration_id ORDER BY r.id DESC""").fetchall()
        return [dict(r) for r in rows]

def remove_runner(runner_id):
    with connect() as db:
        cur=db.execute("DELETE FROM action_runners WHERE id=?",(runner_id,))
        return cur.rowcount>0

def dispatch(runner_id, inputs=None):
    runner=None; token=None; integ=None
    with connect() as db:
        r=db.execute("""SELECT r.*,i.provider,i.base_url,i.token_ciphertext FROM action_runners r JOIN integrations i ON i.id=r.integration_id WHERE r.id=?""",(runner_id,)).fetchone()
        if r: runner=dict(r)
    if not runner: raise ValueError("Runner not found")
    token=_open(runner.pop("token_ciphertext")); provider=runner["provider"]
    inputs=inputs or {}
    if not isinstance(inputs,dict) or len(inputs)>30: raise ValueError("Inputs must be a JSON object with at most 30 fields")
    if any(not isinstance(k,str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]{0,63}",k) or not isinstance(v,(str,int,float,bool)) for k,v in inputs.items()):
        raise ValueError("Runner input keys and values must be simple scalar values")
    if provider=="github":
        path=urllib.parse.quote(runner["workflow"],safe="")
        repo=urllib.parse.quote(runner["repo"],safe="/")
        url=f"https://api.github.com/repos/{repo}/actions/workflows/{path}/dispatches"
        body={"ref":runner["ref"],"inputs":{k:str(v) for k,v in inputs.items()}}
    else:
        project=urllib.parse.quote(runner["repo"],safe="")
        url=f"{runner['base_url']}/api/v4/projects/{project}/pipeline"
        body={"ref":runner["ref"],"variables":[{"key":k,"value":str(v)} for k,v in inputs.items()]}
    status,_=_request(url,token,provider,"POST",body)
    return {"ok":status in (200,201,202,204),"provider":provider,"runner":runner["name"],"repository":runner["repo"],"ref":runner["ref"],"status_code":status}
