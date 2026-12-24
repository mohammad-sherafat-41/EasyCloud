# Dashboard authentication and access control

The dashboard uses SQLite (Python standard library; no external database package) for local identity and access management.

## Features

- Individual accounts instead of one shared Nginx Basic Auth credential.
- Roles: `admin`, `operator`, and `viewer`.
- PBKDF2-HMAC-SHA256 password hashes with per-user random salts.
- Opaque, random session cookies; only SHA-256 hashes of session tokens are stored.
- HttpOnly, SameSite=Strict cookies; Secure is enabled when Nginx forwards HTTPS.
- Session expiry (12 hours by default) and immediate session revocation when an account is disabled.
- Audit events for login, failed login, logout, user creation, disabling accounts, MCP token rotation and n8n operations.
- Admin-only user management panel and API.
- MCP bearer token is no longer returned by the normal dashboard settings endpoint. A newly rotated token is shown only in the successful rotation response.

## Roles

| Capability | Admin | Operator | Viewer |
|---|---:|---:|---:|
| View status, projects, services and artifacts | Yes | Yes | Yes |
| Create projects and services | Yes | Yes | No |
| Deploy/restart/stop services | Yes | Yes | No |
| Manage artifacts | Yes | Yes | No |
| Restart/read n8n and rotate MCP token | Yes | No | No |
| Create/disable dashboard users and view audit events | Yes | No | No |

## First-run administrator bootstrap

Set these environment variables for the dashboard service before its first start:

- `DASHBOARD_ADMIN_USERNAME` — initial administrator username.
- `DASHBOARD_ADMIN_PASSWORD` — initial administrator password (use a unique password of at least 16 characters).
- Optional: `DASHBOARD_ADMIN_DISPLAY_NAME`.
- Optional: `DASHBOARD_DB_PATH` (default: `/opt/apps/server-dashboard/dashboard.sqlite3`).
- Optional: `DASHBOARD_SESSION_TTL` in seconds (default: `43200`).

On startup, the app creates the initial admin only when the users table is empty. The bootstrap password is not stored in plaintext. Remove the bootstrap password from the service environment after the first successful initialization. Do not commit credentials to Git.

The service account must be able to write to the database directory. The SQLite database file is restricted to mode 0600. Back up the database together with the dashboard's normal configuration backup; it contains user identities and audit history.

## Deployment notes

1. Back up the current dashboard directory and Nginx configuration.
2. Deploy both `dashboard/server.py` and `dashboard/auth_db.py` together into the same application directory (the server imports `auth_db` from that directory).
3. Configure the bootstrap environment variables in the dashboard systemd unit or its protected EnvironmentFile.
4. Apply the updated Nginx dashboard location: database login now replaces the previous shared Basic Auth gate. Keep HTTPS enabled.
5. Restart the dashboard service and Nginx, then verify the login page and initial admin login.
6. Create individual operator/viewer accounts from the dashboard's user-management panel.
7. Remove the bootstrap password from the service environment after the admin account exists.

Do not deploy only one of the two Python files. Do not delete the SQLite database when updating the application.

## API

- `POST /api/auth/login` — JSON: `{"username":"...","password":"..."}`; sets the session cookie.
- `POST /api/auth/logout` — revokes the current session.
- `GET /api/auth/me` — current user information.
- `GET /api/users` — admin only.
- `POST /api/users` — admin only; JSON fields: `username`, `display_name`, `password`, `role`.
- `DELETE /api/users?id=<id>` — admin only; disables the account and revokes its sessions.
- `GET /api/audit` — admin only.

Passwords for newly created users must be at least 12 characters. Role changes and password resets are not yet exposed in the UI/API; accounts can currently be created or disabled. Re-enabling and password reset workflows should be added before broad multi-user rollout.

## Operational caveats

This change adds application authentication and role checks, but it does not yet include login throttling, password-reset email, MFA, configurable per-project permissions, or a full audit-log UI. Review these before exposing the dashboard to a large team. The app should remain behind HTTPS and the existing Nginx rate limit.
