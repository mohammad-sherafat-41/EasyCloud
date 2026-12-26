# `GEMINI.md` — Connect Gemini CLI / Antigravity to `easycloud-host`

## 1. Gemini CLI / Antigravity MCP Config
Add to `~/.gemini/settings.json` (or `mcp_config.json`):
```json
{
  "mcpServers": {
    "easycloud-host": {
      "httpUrl": "https://cloud.example.com/mcp",
      "headers": {
        "Authorization": "Bearer <YOUR_MCP_TOKEN>"
      }
    }
  }
}
```
*(Rotate or copy the latest token anytime from `https://cloud.example.com/` → MCP / n8n Settings.)*

## 2. System / Workspace Instructions (Paste into `GEMINI.md`)
```markdown
# EasyCloud Infrastructure Context (`easycloud-host`)

Use the `easycloud-host` MCP server to manage server health, projects, GitHub repo deployments, and n8n workflows (`https://cloud.example.com/n8n/`).

## Available MCP Tools
- `server_status`: Inspect server resources, systemd services, k8s readiness, and Docker containers.
- `list_repos`: Search GitHub repositories to attach to a service.
- `list_projects`: View projects and services.
- `add_project` / `delete_project`: Create or remove projects.
- `add_service` / `delete_service`: Register a GitHub repo (`owner/name`, `branch`, `port`) under a project.
- `deploy_service`: Deploy a service via `git` + `docker compose up -d --build`.
- `service_action`: `restart`, `stop`, or `logs`.
- `trigger_n8n_webhook`: Trigger an n8n workflow webhook.

## Operational Rules
- Verify current state with `server_status` / `list_projects` first.
- Require explicit confirmation before destructive actions (`delete_project`, `delete_service`, `stop`).
- Keep all tokens and `.env` credentials secret.
```
