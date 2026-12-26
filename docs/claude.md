# `CLAUDE.md` — Connect Claude to `easycloud-host`

## 1. Claude Desktop / Claude Code MCP Config
Add to `~/.claude.json` or `claude_desktop_config.json`:
```json
{
  "mcpServers": {
    "easycloud-host": {
      "url": "https://cloud.example.com/mcp",
      "headers": {
        "Authorization": "Bearer <YOUR_MCP_TOKEN>"
      }
    }
  }
}
```
*(Rotate or copy the latest token anytime from `https://cloud.example.com/` → MCP / n8n Settings.)*

## 2. Project Instructions (Paste into `CLAUDE.md` or Project Prompt)
```markdown
# EasyCloud Operations (`easycloud-host`)

You manage projects, services, deployments, and n8n workflows on `easycloud-host` (`https://cloud.example.com/`) using the `easycloud-host` MCP server.

## MCP Tools
- `server_status` — Inspect RAM, disk, systemd services, Kubernetes readiness, and Docker containers.
- `list_repos` — Search available GitHub repositories before adding a service.
- `list_projects` — List all projects and services.
- `add_project` / `delete_project` — Organize services under projects.
- `add_service` / `delete_service` — Attach a GitHub repo (`owner/name`), `branch`, and `port` to a project.
- `deploy_service` — Clone/pull and run `docker compose up -d --build`.
- `service_action` — `restart`, `stop`, or `logs` for a service.
- `trigger_n8n_webhook` — Trigger n8n workflows under `/n8n/webhook/<webhookPath>`.

## Guardrails
- Check `list_projects` and `server_status` before deploying or modifying services.
- Never delete projects/services or stop production containers without explicit user confirmation.
- Never print `.env` secrets or Bearer tokens in responses.
```
