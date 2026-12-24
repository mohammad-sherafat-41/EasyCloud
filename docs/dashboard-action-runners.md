# GitHub / GitLab integrations and action runners

The dashboard can connect provider accounts, store API credentials encrypted in SQLite, define declarative runner entries, and dispatch GitHub Actions workflows or GitLab CI pipelines.

## Security model

- Provider credentials are encrypted with AES-256-GCM before being stored in SQLite.
- The encryption key is supplied separately through `DASHBOARD_SECRET_KEY`; it is never stored in the database or repository.
- The raw provider token is accepted only at creation time and is not returned by list APIs.
- The provider connection is validated before its credential is stored.
- Admins manage provider integrations and runner definitions.
- Admins and operators can view configured runners and dispatch them; viewers cannot.
- Dispatch accepts a bounded JSON object of scalar workflow inputs / pipeline variables. It does not execute arbitrary shell commands on the dashboard host.
- Integration and runner create/delete/dispatch actions are added to the dashboard audit log.

## Configure encryption key

Generate a strong key on the VPS and store it in the protected systemd EnvironmentFile for the dashboard service:

```bash
openssl rand -base64 32
```

Set the resulting value as:

```env
DASHBOARD_SECRET_KEY=<generated-32-byte-base64-key>
```

Keep this key backed up separately from the SQLite database. Losing it makes stored provider tokens unrecoverable. Do not rotate it without first decrypting and re-encrypting all integration credentials. Do not commit the key to Git.

Install the dashboard dependency:

```bash
python3 -m pip install -r dashboard/requirements.txt
```

Restart the dashboard service after configuring the key. Existing dashboard login and user management continue to use the same SQLite database.

## Connect GitHub

Create a fine-grained personal access token with only the required repository access and Actions permission to read repository metadata and dispatch workflows. For private repositories, grant access only to the repositories the dashboard needs.

In the dashboard:
1. Select GitHub.
2. Enter a connection name and token.
3. Select **Connect and validate**.
4. The dashboard verifies the token against GitHub and stores it encrypted.

GitHub workflows must include the `workflow_dispatch` trigger. Configure the runner with:
- Repository: `owner/repository`
- Workflow: workflow filename such as `deploy.yml` or its workflow ID
- Ref: branch or tag to run

The workflow must declare any inputs expected by your custom workflow. The current dashboard dispatch UI sends an empty input object; the API supports scalar input fields.

## Connect GitLab

Create a GitLab personal access token with the minimum `api` scope needed to create pipelines for the target projects. Enter the GitLab instance URL for self-managed installations; HTTPS is required.

Configure the runner with:
- Project: URL-encoded project path (for example `group/subgroup/project`) or numeric project ID
- Workflow label: descriptive value (the GitLab API pipeline endpoint is used)
- Ref: branch or tag

The dashboard triggers the GitLab project pipeline endpoint using the connected token. Pipeline variables are supported by the dispatch API.

## API endpoints

All endpoints require an authenticated dashboard session.

- `GET /api/integrations` — admin only; list integration metadata, never tokens.
- `POST /api/integrations` — admin only; `provider`, `name`, `token`, optional `base_url`.
- `DELETE /api/integrations?id=<id>` — admin only; deletes the integration and its dependent runners.
- `GET /api/runners` — authenticated users; list configured runner definitions.
- `POST /api/runners` — admin only; `name`, `integration_id`, `repo`, `workflow`, `ref`.
- `DELETE /api/runners?id=<id>` — admin only.
- `POST /api/runners/dispatch` — admin/operator; `runner_id` and optional `inputs` object.

Example dispatch body:

```json
{
  "runner_id": 1,
  "inputs": {
    "environment": "staging",
    "release_tag": "v1.2.3"
  }
}
```

## Important operational notes

- This first implementation supports provider-token connections, not OAuth authorization-code flows or GitHub App installations.
- Dispatch requests are asynchronous at the provider; a successful API response means the run was accepted, not that the pipeline succeeded.
- Run status polling, logs, cancellation, approval gates, per-runner access policies and webhook callbacks are future enhancements.
- Restrict provider tokens to dedicated automation identities and rotate them at the provider when needed. Deleting an integration removes the encrypted credential from the dashboard database.
- Keep the dashboard behind HTTPS and the existing Nginx request rate limit.
