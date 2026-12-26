import http from "node:http";
import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";

const PORT = Number(process.env.PORT || 8096);
const ISSUER = (process.env.OAUTH_ISSUER || "https://cloud.example.com").replace(/\/+$/, "");
const UPSTREAM_MCP = (process.env.UPSTREAM_MCP_URL || "http://127.0.0.1:8095").replace(/\/+$/, "");
const UPSTREAM_TOKEN = process.env.UPSTREAM_MCP_TOKEN || "";
const DASHBOARD_AUTH_URL = process.env.DASHBOARD_AUTH_URL || "http://127.0.0.1:8090/api/auth/login";
const DATA_DIR = process.env.DATA_DIR || "/data";
const STATE_FILE = path.join(DATA_DIR, "oauth_state.json");
const ALLOW_STATIC_BEARER = process.env.ALLOW_STATIC_BEARER !== "false";

fs.mkdirSync(DATA_DIR, { recursive: true });

function loadState() {
  try {
    if (fs.existsSync(STATE_FILE)) {
      return JSON.parse(fs.readFileSync(STATE_FILE, "utf8"));
    }
  } catch {}
  return { clients: {}, codes: {}, tokens: {}, refreshes: {} };
}

function saveState(st) {
  const now = Date.now();
  for (const [k, v] of Object.entries(st.codes)) if (v.exp < now) delete st.codes[k];
  for (const [k, v] of Object.entries(st.tokens)) if (v.exp < now) delete st.tokens[k];
  for (const [k, v] of Object.entries(st.refreshes)) if (v.exp < now) delete st.refreshes[k];
  fs.writeFileSync(STATE_FILE, JSON.stringify(st, null, 2), { mode: 0o600 });
}

let state = loadState();
if (!state.clients["chatgpt-mcp"]) {
  state.clients["chatgpt-mcp"] = {
    client_id: "chatgpt-mcp",
    client_secret: process.env.STATIC_CLIENT_SECRET || crypto.randomBytes(24).toString("hex"),
    redirect_uris: [
      "https://chatgpt.com/connector_platform_oauth_redirect",
      "https://chat.openai.com/aip/oauth/callback"
    ],
    client_name: "ChatGPT Custom MCP",
    token_endpoint_auth_method: "none"
  };
  saveState(state);
}

function b64url(buf) {
  return buf.toString("base64").replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

function pkceS256(verifier) {
  return b64url(crypto.createHash("sha256").update(verifier).digest());
}

function escHtml(s) {
  return String(s || "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

function sendJson(res, status, obj, extraHeaders = {}) {
  const body = JSON.stringify(obj);
  res.writeHead(status, {
    "Content-Type": "application/json; charset=utf-8",
    "Cache-Control": "no-store",
    ...extraHeaders
  });
  res.end(body);
}

function readBody(req, limit = 1024 * 1024) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    let size = 0;
    req.on("data", c => {
      size += c.length;
      if (size > limit) {
        reject(new Error("Payload too large"));
        req.destroy();
        return;
      }
      chunks.push(c);
    });
    req.on("end", () => resolve(Buffer.concat(chunks)));
    req.on("error", reject);
  });
}

async function verifyDashboardUser(username, password) {
  const r = await fetch(DASHBOARD_AUTH_URL, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ username, password })
  });
  if (!r.ok) return null;
  const data = await r.json().catch(() => null);
  return data && data.ok ? data.user : null;
}

function isRedirectAllowed(client, redirectUri) {
  if (!redirectUri) return false;
  if (Array.isArray(client.redirect_uris) && client.redirect_uris.includes(redirectUri)) return true;
  try {
    const u = new URL(redirectUri);
    return u.protocol === "https:" && (u.hostname === "chatgpt.com" || u.hostname.endsWith(".openai.com"));
  } catch {
    return false;
  }
}

function authorizeHtml(params, errMsg = "") {
  return `<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Authorize MCP Access · Easy Cloud</title>
<style>
  body{margin:0;background:#0b1120;color:#e2e8f0;font-family:system-ui,sans-serif;display:grid;place-items:center;min-height:100vh}
  .card{width:min(420px,calc(100% - 32px));background:#1e293b;border:1px solid #334155;border-radius:16px;padding:26px;box-shadow:0 20px 50px rgba(0,0,0,.5)}
  h2{margin:0 0 8px;font-size:20px}
  p{margin:0 0 16px;color:#94a3b8;font-size:13.5px;line-height:1.5}
  .scope{background:#0f172a;border:1px solid #334155;border-radius:10px;padding:10px 12px;font-size:12.5px;margin-bottom:16px;color:#93c5fd}
  label{display:block;font-size:12px;margin-bottom:4px;color:#cbd5e1}
  input{box-sizing:border-box;width:100%;padding:11px;margin-bottom:12px;border-radius:8px;border:1px solid #475569;background:#0f172a;color:#f8fafc}
  button{width:100%;padding:12px;border:0;border-radius:8px;background:#0284c7;color:#fff;font-weight:700;cursor:pointer}
  .err{color:#fca5a5;font-size:13px;margin-bottom:12px}
</style>
<div class="card">
  <h2>Authorize Easy Cloud MCP</h2>
  <p>Client <strong>${escHtml(params.client_id)}</strong> is requesting OAuth 2.1 access to your Easy Cloud MCP tools.</p>
  <div class="scope">Scopes: <code>${escHtml(params.scope || "mcp:tools")}</code></div>
  ${errMsg ? `<div class="err">${escHtml(errMsg)}</div>` : ""}
  <form method="POST" action="/oauth/authorize">
    <input type="hidden" name="client_id" value="${escHtml(params.client_id)}">
    <input type="hidden" name="redirect_uri" value="${escHtml(params.redirect_uri)}">
    <input type="hidden" name="response_type" value="${escHtml(params.response_type)}">
    <input type="hidden" name="state" value="${escHtml(params.state)}">
    <input type="hidden" name="scope" value="${escHtml(params.scope)}">
    <input type="hidden" name="code_challenge" value="${escHtml(params.code_challenge)}">
    <input type="hidden" name="code_challenge_method" value="${escHtml(params.code_challenge_method)}">
    <label>Dashboard Username</label>
    <input name="username" autocomplete="username" required>
    <label>Dashboard Password</label>
    <input name="password" type="password" autocomplete="current-password" required>
    <button type="submit">Approve &amp; Connect</button>
  </form>
</div></html>`;
}

const server = http.createServer(async (req, res) => {
  const urlObj = new URL(req.url, ISSUER);
  const p = urlObj.pathname;

  if (req.method === "GET" && p === "/health") {
    return sendJson(res, 200, { ok: true, service: "mcp-oauth-gateway" });
  }

  // RFC 9728 Protected Resource Metadata
  if (req.method === "GET" && (p === "/.well-known/oauth-protected-resource" || p === "/.well-known/oauth-protected-resource/mcp")) {
    return sendJson(res, 200, {
      resource: `${ISSUER}/mcp`,
      authorization_servers: [ISSUER],
      scopes_supported: ["mcp:tools", "mcp:read", "mcp:write"],
      bearer_methods_supported: ["header"]
    });
  }

  // RFC 8414 Authorization Server Metadata
  if (req.method === "GET" && (p === "/.well-known/oauth-authorization-server" || p === "/.well-known/openid-configuration")) {
    return sendJson(res, 200, {
      issuer: ISSUER,
      authorization_endpoint: `${ISSUER}/oauth/authorize`,
      token_endpoint: `${ISSUER}/oauth/token`,
      registration_endpoint: `${ISSUER}/oauth/register`,
      response_types_supported: ["code"],
      grant_types_supported: ["authorization_code", "refresh_token"],
      code_challenge_methods_supported: ["S256"],
      token_endpoint_auth_methods_supported: ["none", "client_secret_post", "client_secret_basic"],
      scopes_supported: ["mcp:tools", "mcp:read", "mcp:write"]
    });
  }

  // RFC 7591 Dynamic Client Registration
  if (req.method === "POST" && (p === "/oauth/register" || p === "/register")) {
    const raw = await readBody(req).catch(() => null);
    let body = {};
    try { body = JSON.parse(raw.toString("utf8")); } catch { return sendJson(res, 400, { error: "invalid_client_metadata" }); }
    const redirects = Array.isArray(body.redirect_uris) ? body.redirect_uris.filter(u => typeof u === "string" && u.startsWith("https://")) : [];
    if (!redirects.length) return sendJson(res, 400, { error: "invalid_redirect_uri" });
    const client_id = "mcp_" + crypto.randomBytes(12).toString("hex");
    const authMethod = body.token_endpoint_auth_method || "none";
    const client_secret = authMethod === "none" ? undefined : crypto.randomBytes(24).toString("hex");
    const rec = {
      client_id,
      ...(client_secret ? { client_secret } : {}),
      client_name: String(body.client_name || "MCP OAuth Client").slice(0, 120),
      redirect_uris: redirects,
      grant_types: ["authorization_code", "refresh_token"],
      response_types: ["code"],
      token_endpoint_auth_method: authMethod,
      client_id_issued_at: Math.floor(Date.now() / 1000)
    };
    state.clients[client_id] = rec;
    saveState(state);
    return sendJson(res, 201, rec);
  }

  // OAuth 2.1 Authorize (GET)
  if (req.method === "GET" && (p === "/oauth/authorize" || p === "/authorize")) {
    const q = Object.fromEntries(urlObj.searchParams.entries());
    const client = state.clients[q.client_id];
    if (!client) return sendJson(res, 400, { error: "invalid_client", error_description: "Unknown client_id" });
    if (!isRedirectAllowed(client, q.redirect_uri)) return sendJson(res, 400, { error: "invalid_request", error_description: "Invalid redirect_uri" });
    if (q.response_type !== "code") return sendJson(res, 400, { error: "unsupported_response_type" });
    if (!q.code_challenge || q.code_challenge_method !== "S256") {
      return sendJson(res, 400, { error: "invalid_request", error_description: "PKCE S256 required" });
    }
    res.writeHead(200, { "Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store" });
    return res.end(authorizeHtml(q));
  }

  // OAuth 2.1 Authorize (POST)
  if (req.method === "POST" && (p === "/oauth/authorize" || p === "/authorize")) {
    const raw = await readBody(req).catch(() => Buffer.alloc(0));
    const form = Object.fromEntries(new URLSearchParams(raw.toString("utf8")).entries());
    const client = state.clients[form.client_id];
    if (!client || !isRedirectAllowed(client, form.redirect_uri) || form.code_challenge_method !== "S256" || !form.code_challenge) {
      return sendJson(res, 400, { error: "invalid_request" });
    }
    const user = await verifyDashboardUser(form.username || "", form.password || "").catch(() => null);
    if (!user) {
      res.writeHead(401, { "Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store" });
      return res.end(authorizeHtml(form, "Invalid dashboard username or password."));
    }
    const code = b64url(crypto.randomBytes(24));
    state.codes[code] = {
      client_id: client.client_id,
      redirect_uri: form.redirect_uri,
      code_challenge: form.code_challenge,
      scope: form.scope || "mcp:tools",
      sub: user.username,
      exp: Date.now() + 120_000
    };
    saveState(state);
    const dest = new URL(form.redirect_uri);
    dest.searchParams.set("code", code);
    if (form.state) dest.searchParams.set("state", form.state);
    res.writeHead(302, { Location: dest.toString(), "Cache-Control": "no-store" });
    return res.end();
  }

  // OAuth 2.1 Token
  if (req.method === "POST" && (p === "/oauth/token" || p === "/token")) {
    const raw = await readBody(req).catch(() => Buffer.alloc(0));
    const ct = (req.headers["content-type"] || "").toLowerCase();
    const params = ct.includes("application/json")
      ? JSON.parse(raw.toString("utf8") || "{}")
      : Object.fromEntries(new URLSearchParams(raw.toString("utf8")).entries());

    // Optional Basic Auth client credentials
    let basicCid = "", basicSecret = "";
    const authHdr = req.headers.authorization || "";
    if (authHdr.startsWith("Basic ")) {
      const dec = Buffer.from(authHdr.slice(6), "base64").toString("utf8");
      const idx = dec.indexOf(":");
      if (idx >= 0) { basicCid = dec.slice(0, idx); basicSecret = dec.slice(idx + 1); }
    }
    const clientId = params.client_id || basicCid;
    const clientSecret = params.client_secret || basicSecret;
    const client = state.clients[clientId];
    if (!client) return sendJson(res, 401, { error: "invalid_client" });
    if (client.client_secret && client.token_endpoint_auth_method !== "none" && clientSecret !== client.client_secret) {
      return sendJson(res, 401, { error: "invalid_client" });
    }

    if (params.grant_type === "authorization_code") {
      const rec = state.codes[params.code];
      delete state.codes[params.code];
      if (!rec || rec.exp < Date.now() || rec.client_id !== clientId || rec.redirect_uri !== params.redirect_uri) {
        saveState(state);
        return sendJson(res, 400, { error: "invalid_grant" });
      }
      if (!params.code_verifier || pkceS256(params.code_verifier) !== rec.code_challenge) {
        saveState(state);
        return sendJson(res, 400, { error: "invalid_grant", error_description: "PKCE verification failed" });
      }
      const accessToken = b64url(crypto.randomBytes(32));
      const refreshToken = b64url(crypto.randomBytes(32));
      state.tokens[accessToken] = { sub: rec.sub, client_id: clientId, scope: rec.scope, exp: Date.now() + 3600_000 };
      state.refreshes[refreshToken] = { sub: rec.sub, client_id: clientId, scope: rec.scope, exp: Date.now() + 30 * 86400_000 };
      saveState(state);
      return sendJson(res, 200, {
        access_token: accessToken,
        token_type: "Bearer",
        expires_in: 3600,
        refresh_token: refreshToken,
        scope: rec.scope
      });
    }

    if (params.grant_type === "refresh_token") {
      const rec = state.refreshes[params.refresh_token];
      if (!rec || rec.exp < Date.now() || rec.client_id !== clientId) {
        return sendJson(res, 400, { error: "invalid_grant" });
      }
      delete state.refreshes[params.refresh_token];
      const accessToken = b64url(crypto.randomBytes(32));
      const refreshToken = b64url(crypto.randomBytes(32));
      state.tokens[accessToken] = { sub: rec.sub, client_id: clientId, scope: rec.scope, exp: Date.now() + 3600_000 };
      state.refreshes[refreshToken] = { sub: rec.sub, client_id: clientId, scope: rec.scope, exp: Date.now() + 30 * 86400_000 };
      saveState(state);
      return sendJson(res, 200, {
        access_token: accessToken,
        token_type: "Bearer",
        expires_in: 3600,
        refresh_token: refreshToken,
        scope: rec.scope
      });
    }

    return sendJson(res, 400, { error: "unsupported_grant_type" });
  }

  // Protected MCP Proxy
  if (p === "/mcp" || p.startsWith("/mcp/")) {
    const auth = req.headers.authorization || "";
    const bearer = auth.startsWith("Bearer ") ? auth.slice(7).trim() : "";
    const tokRec = bearer ? state.tokens[bearer] : null;
    const isValidOAuth = !!(tokRec && tokRec.exp > Date.now());
    const isValidStatic = ALLOW_STATIC_BEARER && UPSTREAM_TOKEN && bearer === UPSTREAM_TOKEN;

    if (!isValidOAuth && !isValidStatic) {
      return sendJson(
        res,
        401,
        { error: "unauthorized", error_description: "Valid OAuth 2.1 Bearer token required" },
        { "WWW-Authenticate": `Bearer resource_metadata="${ISSUER}/.well-known/oauth-protected-resource", scope="mcp:tools"` }
      );
    }

    const reqBody = req.method === "GET" || req.method === "HEAD" ? undefined : await readBody(req).catch(() => Buffer.alloc(0));
    const fwdHeaders = { ...req.headers };
    delete fwdHeaders.host;
    delete fwdHeaders["content-length"];
    fwdHeaders.authorization = `Bearer ${UPSTREAM_TOKEN}`;

    const upstreamResp = await fetch(`${UPSTREAM_MCP}${req.url}`, {
      method: req.method,
      headers: fwdHeaders,
      body: reqBody
    });
    const respHeaders = {};
    upstreamResp.headers.forEach((v, k) => {
      if (!["transfer-encoding", "connection"].includes(k.toLowerCase())) respHeaders[k] = v;
    });
    res.writeHead(upstreamResp.status, respHeaders);
    if (!upstreamResp.body) return res.end();
    for await (const chunk of upstreamResp.body) {
      res.write(chunk);
    }
    return res.end();
  }

  return sendJson(res, 404, { error: "not_found" });
});

server.listen(PORT, "127.0.0.1", () => {
  console.log(`McpOAuthGateway listening on 127.0.0.1:${PORT} -> ${UPSTREAM_MCP}`);
});
