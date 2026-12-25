"""Main CLI entrypoint for EasyCloud (`easycloud`)."""

from __future__ import annotations

import argparse
import getpass
import json
import sys
from typing import Any

from easycloud_cli import __version__
from easycloud_cli.client import EasyCloudClient, EasyCloudError, redact_data
from easycloud_cli.preflight import (
    detect_workspace,
    generate_random_subdomain,
    run_doctor,
    run_preflight,
    sync_workspace_repo,
)
from easycloud_cli.tui import fuzzy_filter, render_table, run_interactive_menu


def _normalize_argv(argv: list[str]) -> list[str]:
    """Allow global flags like --json anywhere in argv."""
    globals_first: list[str] = []
    rest: list[str] = []
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "--json":
            globals_first.append(tok)
        elif tok in {"--url", "--config"} and i + 1 < len(argv):
            globals_first.extend([tok, argv[i + 1]])
            i += 1
        elif tok.startswith("--url=") or tok.startswith("--config="):
            globals_first.append(tok)
        else:
            rest.append(tok)
        i += 1
    return globals_first + rest


def _emit(payload: Any, as_json: bool, table_spec: tuple[str, list[str], list[list[str]]] | None = None) -> None:
    safe_payload = redact_data(payload)
    if as_json:
        print(json.dumps(safe_payload, indent=2, ensure_ascii=False))
        return
    if table_spec is not None:
        title, cols, rows = table_spec
        print(render_table(title, cols, rows), end="")
        return
    if isinstance(safe_payload, dict):
        for k, v in safe_payload.items():
            print(f"{k}: {v}")
    else:
        print(safe_payload)


def _completion_script(shell: str) -> str:
    cmds = "login logout whoami doctor up app deploy svc action apk wf users completion"
    if shell == "bash":
        return (
            "_easycloud_completions() {\n"
            "  local cur=\"${COMP_WORDS[COMP_CWORD]}\"\n"
            f"  COMPREPLY=( $(compgen -W \"{cmds} --json --help --version\" -- \"$cur\") )\n"
            "}\n"
            "complete -F _easycloud_completions easycloud\n"
        )
    if shell == "zsh":
        return (
            "#compdef easycloud\n"
            "_easycloud() {\n"
            f"  local -a commands=({cmds})\n"
            "  _describe 'command' commands\n"
            "}\n"
            "compdef _easycloud easycloud\n"
        )
    if shell == "fish":
        lines = [
            f"complete -c easycloud -f -n '__fish_use_subcommand' -a '{c}'"
            for c in cmds.split()
        ]
        lines.append("complete -c easycloud -l json -d 'Output JSON'")
        return "\n".join(lines) + "\n"
    raise EasyCloudError(f"Unsupported shell: {shell}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="easycloud",
        description="Smart, self-guiding CLI & TUI for EasyCloud",
    )
    parser.add_argument("--version", action="version", version=f"easycloud {__version__}")
    parser.add_argument("--json", action="store_true", help="Output structured JSON")
    parser.add_argument("--url", help="EasyCloud server URL (overrides config)")
    parser.add_argument("--config", help="Path to config.json (default ~/.config/easycloud/config.json)")

    sub = parser.add_subparsers(dest="command")

    # login
    p_login = sub.add_parser("login", help="Authenticate to local or remote EasyCloud")
    p_login.add_argument("--url", dest="login_url", help="Remote or local EasyCloud URL")
    p_login.add_argument("--username", "-u", help="Username for mc_session login")
    p_login.add_argument("--password", "-p", help="Password for mc_session login")
    p_login.add_argument("--token", "-t", help="MCP / API Bearer token")
    p_login.add_argument("--local", action="store_true", help="Connect to local 127.0.0.1:8090")

    # logout & whoami
    sub.add_parser("logout", help="Revoke session and clear stored credentials")
    sub.add_parser("whoami", help="Show active EasyCloud user and connection mode")

    # doctor
    p_doc = sub.add_parser("doctor", help="Run 1-command EasyCloud diagnostics")
    p_doc.add_argument("--fix", action="store_true", help="Attempt safe automatic fixes (e.g. chmod 0600)")

    # up
    p_up = sub.add_parser("up", help="Smart pre-flight, stack detect, repo sync, and deploy")
    p_up.add_argument("--app", help="App name (defaults to directory name)")
    p_up.add_argument("--repo", help="GitHub repo (owner/name)")
    p_up.add_argument("--branch", default="main", help="Git branch (default: main)")
    p_up.add_argument("--env", choices=["test", "prod"], default="test", help="Target environment")
    p_up.add_argument("--random-domain", action="store_true", help="Generate <app>-<env>-xxxx.<base_domain>")
    p_up.add_argument("--domain", help="Custom domain host")
    p_up.add_argument("--base-domain", default="easycloud.local", help="Base domain for random subdomain")
    p_up.add_argument("--path", default=".", help="Workspace path to inspect")
    p_up.add_argument("--dry-run", action="store_true", help="Preview deployment without applying")

    # app
    p_app = sub.add_parser("app", help="Manage EasyCloud applications")
    app_sub = p_app.add_subparsers(dest="app_cmd", required=True)
    p_app_list = app_sub.add_parser("list", help="List applications")
    p_app_list.add_argument("--search", "-q", default="", help="Fuzzy filter by name/repo/domain")
    p_app_create = app_sub.add_parser("create", help="Create an application")
    p_app_create.add_argument("name", help="App name")
    p_app_create.add_argument("--repo", default="", help="Git repo (owner/name)")
    p_app_create.add_argument("--branch", default="main", help="Git branch")
    p_app_create.add_argument("--domain", default="", help="App domain")
    p_app_create.add_argument("--target", default="vm_compose", help="Target type (vm_compose|k8s)")
    p_app_del = app_sub.add_parser("delete", help="Delete an application")
    p_app_del.add_argument("app_id", help="App ID or name")

    # deploy
    p_dep = sub.add_parser("deploy", help="Deploy an application")
    p_dep.add_argument("app", help="App ID or name")
    p_dep.add_argument("--env", choices=["test", "prod"], default="test", help="Deployment environment")
    dom_grp = p_dep.add_mutually_exclusive_group()
    dom_grp.add_argument("--random-domain", action="store_true", help="Assign random <app>-<env>-xxxx domain")
    dom_grp.add_argument("--domain", help="Custom domain host")
    p_dep.add_argument("--base-domain", default="easycloud.local", help="Base domain for random subdomain")
    p_dep.add_argument("--dry-run", action="store_true", help="Dry-run deployment")

    # svc
    p_svc = sub.add_parser("svc", help="Manage services and Kubernetes workloads")
    svc_sub = p_svc.add_subparsers(dest="svc_cmd", required=True)
    p_svc_status = svc_sub.add_parser("status", help="Show service/cluster status")
    p_svc_status.add_argument("--namespace", default="apps", help="Kubernetes namespace")
    p_svc_status.add_argument("--name", default="", help="Optional job/service name")
    p_svc_logs = svc_sub.add_parser("logs", help="Fetch service or job logs")
    p_svc_logs.add_argument("service", help="Service or job name")
    p_svc_logs.add_argument("--project", default="", help="Project ID (for compose services)")
    p_svc_logs.add_argument("--namespace", default="apps", help="Kubernetes namespace")
    p_svc_restart = svc_sub.add_parser("restart", help="Restart/rollout a service")
    p_svc_restart.add_argument("service", help="Service or deployment name")
    p_svc_restart.add_argument("--project", default="", help="Project ID")
    p_svc_restart.add_argument("--namespace", default="apps", help="Kubernetes namespace")
    p_svc_scale = svc_sub.add_parser("scale", help="Scale a Kubernetes service")
    p_svc_scale.add_argument("service", help="Service name")
    p_svc_scale.add_argument("--replicas", type=int, required=True, help="Desired replicas")
    p_svc_scale.add_argument("--namespace", default="apps", help="Kubernetes namespace")
    p_svc_del = svc_sub.add_parser("delete", help="Delete a service")
    p_svc_del.add_argument("service", help="Service ID or name")
    p_svc_del.add_argument("--project", default="", help="Project ID")
    p_svc_del.add_argument("--namespace", default="apps", help="Kubernetes namespace")

    # action
    p_act = sub.add_parser("action", help="Invoke integration/tool actions")
    act_sub = p_act.add_subparsers(dest="action_cmd", required=True)
    p_act_run = act_sub.add_parser("run", help="Run a tool capability")
    p_act_run.add_argument("tool_id", help="Tool ID")
    p_act_run.add_argument("capability_id", help="Capability ID")
    p_act_run.add_argument("--input", default="{}", help="JSON payload string")

    # apk
    p_apk = sub.add_parser("apk", help="List and download Android APK / build artifacts")
    apk_sub = p_apk.add_subparsers(dest="apk_cmd", required=True)
    apk_sub.add_parser("list", help="List available APK/build artifacts")
    p_apk_dl = apk_sub.add_parser("download", help="Download an artifact")
    p_apk_dl.add_argument("file", help="Artifact filename")
    p_apk_dl.add_argument("--out", default="", help="Output file path")

    # wf
    p_wf = sub.add_parser("wf", help="Manage Mini Cloud / Kestra workflows and secrets")
    wf_sub = p_wf.add_subparsers(dest="wf_cmd", required=True)
    wf_sub.add_parser("list", help="List registered workflows")
    p_wf_attach = wf_sub.add_parser("attach", help="Attach a workflow rule to a git source")
    p_wf_attach.add_argument("--source-id", required=True, help="Git source ID")
    p_wf_attach.add_argument("--workflow-id", required=True, help="Workflow ID")
    p_wf_attach.add_argument("--name", required=True, help="Rule name")
    p_wf_sec = wf_sub.add_parser("secrets", help="Manage workflow secrets (never prints raw values)")
    p_wf_sec.add_argument("--app", required=True, help="App ID or name")
    p_wf_sec.add_argument("--set", action="append", default=[], help="KEY=VALUE secret pair")

    # users
    p_users = sub.add_parser("users", help="Manage pending user registrations")
    usr_sub = p_users.add_subparsers(dest="users_cmd", required=True)
    usr_sub.add_parser("pending", help="List pending users")
    p_usr_app = usr_sub.add_parser("approve", help="Approve a pending user")
    p_usr_app.add_argument("user_id", help="User ID")
    p_usr_rej = usr_sub.add_parser("reject", help="Reject/disable a user")
    p_usr_rej.add_argument("user_id", help="User ID")

    # completion
    p_comp = sub.add_parser("completion", help="Generate shell completion script")
    p_comp.add_argument("shell", choices=["bash", "zsh", "fish"], help="Target shell")

    return parser


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    parser = build_parser()
    args = parser.parse_args(_normalize_argv(raw_argv))

    client = EasyCloudClient(
        base_url=args.url,
        config_path=args.config,
    )

    if not args.command:
        if args.json:
            _emit({"error": "No subcommand provided for --json mode"}, as_json=True)
            return 2
        return run_interactive_menu(client)

    try:
        if args.command == "completion":
            print(_completion_script(args.shell), end="")
            return 0

        if args.command == "login":
            username = args.username
            password = args.password
            if not args.local and not args.token:
                if not username and sys.stdin.isatty():
                    username = input("Username: ").strip()
                if username and not password and sys.stdin.isatty():
                    password = getpass.getpass("Password: ")
            res = client.login(
                url=args.login_url or args.url,
                username=username,
                password=password,
                token=args.token,
                local=args.local,
            )
            _emit(res, args.json)
            return 0

        if args.command == "logout":
            _emit(client.logout(), args.json)
            return 0

        if args.command == "whoami":
            _emit(client.whoami(), args.json)
            return 0

        if args.command == "doctor":
            diag = run_doctor(client, fix=args.fix)
            rows = [
                [c.get("name", ""), c.get("status", ""), c.get("message", ""), c.get("fix") or "-"]
                for c in diag.get("checks", [])
            ]
            _emit(diag, args.json, ("EasyCloud Doctor", ["Check", "Status", "Message", "Fix"], rows))
            return 0 if diag.get("ok") else 1

        if args.command == "up":
            from pathlib import Path

            preflight = run_preflight(client, workspace_path=args.path)
            detected = detect_workspace(client, path=args.path, repo=args.repo)
            sync_res = sync_workspace_repo(client, repo=args.repo, branch=args.branch) if args.repo else None
            app_name = args.app or Path(args.path).resolve().name
            domain = args.domain or (
                generate_random_subdomain(app_name, args.env, args.base_domain)
                if args.random_domain
                else ""
            )
            deploy_payload = {
                "name": app_name,
                "source_type": "git",
                "source_config": {"repo": args.repo or "", "branch": args.branch},
                "domain": domain,
                "deploy_now": True,
                "dry_run": args.dry_run,
            }
            created = client.post("/api/apps", deploy_payload)
            _emit(
                {
                    "ok": True,
                    "preflight": preflight,
                    "detected": detected,
                    "sync": sync_res,
                    "app": created.get("app", created),
                    "domain": domain,
                },
                args.json,
            )
            return 0

        if args.command == "app":
            if args.app_cmd == "list":
                res = client.get("/api/apps")
                apps = fuzzy_filter(args.search, res.get("apps", []))
                rows = [
                    [str(a.get("id", "")), str(a.get("name", "")), str(a.get("domain", "")), str(a.get("target_type", ""))]
                    for a in apps
                ]
                _emit({"apps": apps}, args.json, ("Apps", ["ID", "Name", "Domain", "Target"], rows))
                return 0
            if args.app_cmd == "create":
                res = client.post(
                    "/api/apps",
                    {
                        "name": args.name,
                        "source_type": "git",
                        "source_config": {"repo": args.repo, "branch": args.branch},
                        "domain": args.domain,
                        "target_type": args.target,
                    },
                )
                _emit(res, args.json)
                return 0
            if args.app_cmd == "delete":
                _emit(client.delete(f"/api/apps/{args.app_id}"), args.json)
                return 0

        if args.command == "deploy":
            domain = args.domain
            if args.random_domain:
                domain = generate_random_subdomain(args.app, args.env, args.base_domain)
            payload: dict[str, Any] = {
                "env": args.env,
                "dry_run": args.dry_run,
            }
            if domain:
                payload["domain"] = domain
            res = client.post(f"/api/apps/{args.app}/deploy", payload)
            if domain and isinstance(res, dict):
                res.setdefault("domain", domain)
            _emit(res, args.json)
            return 0

        if args.command == "svc":
            if args.svc_cmd == "status":
                res = client.get("/api/status")
                rows = [[str(k), str(v)] for k, v in res.items() if not isinstance(v, (dict, list))]
                _emit(res, args.json, ("Service Status", ["Metric", "Value"], rows))
                return 0
            if args.svc_cmd == "logs":
                if args.project:
                    res = client.post("/api/services/action", {"projectId": args.project, "serviceId": args.service, "action": "logs"})
                else:
                    res = client.get("/api/kubernetes/jobs", {"namespace": args.namespace, "name": args.service, "logs": "1"})
                _emit(res, args.json)
                return 0
            if args.svc_cmd == "restart":
                if args.project:
                    res = client.post("/api/services/action", {"projectId": args.project, "serviceId": args.service, "action": "restart"})
                else:
                    res = client.post("/api/kubernetes/apps/rollout", {"name": args.service, "namespace": args.namespace})
                _emit(res, args.json)
                return 0
            if args.svc_cmd == "scale":
                res = client.post("/api/kubernetes/apps", {"name": args.service, "namespace": args.namespace, "replicas": args.replicas})
                _emit(res, args.json)
                return 0
            if args.svc_cmd == "delete":
                if args.project:
                    res = client.delete("/api/services", {"projectId": args.project, "serviceId": args.service})
                else:
                    res = client.post("/api/kubernetes/apps/delete", {"name": args.service, "namespace": args.namespace})
                _emit(res, args.json)
                return 0

        if args.command == "action" and args.action_cmd == "run":
            payload = json.loads(args.input)
            res = client.post(f"/api/tools/{args.tool_id}/operations/{args.capability_id}", {"input": payload})
            _emit(res, args.json)
            return 0

        if args.command == "apk":
            if args.apk_cmd == "list":
                res = client.get("/api/artifacts")
                local = res.get("local", [])
                rows = [[str(a.get("name", "")), str(a.get("size", 0))] for a in local]
                _emit(res, args.json, ("APK / Build Artifacts", ["Filename", "Size"], rows))
                return 0
            if args.apk_cmd == "download":
                dest = args.out or args.file
                out_path = client.download_file("/api/artifacts/download", dest, params={"file": args.file})
                _emit({"ok": True, "file": args.file, "saved_to": str(out_path)}, args.json)
                return 0

        if args.command == "wf":
            if args.wf_cmd == "list":
                res = client.get("/api/automation/workflows")
                wfs = res.get("workflows", [])
                rows = [[str(w.get("id", "")), str(w.get("name", "")), str(w.get("namespace", ""))] for w in wfs]
                _emit(res, args.json, ("Workflows", ["ID", "Name", "Namespace"], rows))
                return 0
            if args.wf_cmd == "attach":
                res = client.post(
                    "/api/automation/rules",
                    {"source_id": args.source_id, "workflow_id": args.workflow_id, "name": args.name},
                )
                _emit(res, args.json)
                return 0
            if args.wf_cmd == "secrets":
                secrets_map: dict[str, str] = {}
                for pair in args.set:
                    if "=" not in pair:
                        raise EasyCloudError(f"Invalid secret format '{pair}', expected KEY=VALUE")
                    k, v = pair.split("=", 1)
                    secrets_map[k] = v
                res = client.post(f"/api/apps/{args.app}/secrets", {"secrets": secrets_map})
                _emit(res, args.json)
                return 0

        if args.command == "users":
            if args.users_cmd == "pending":
                res = client.get("/api/users")
                users = [
                    u for u in res.get("users", [])
                    if str(u.get("status", "")).lower() == "pending" or not u.get("is_active", True)
                ]
                rows = [[str(u.get("id", "")), str(u.get("username", "")), str(u.get("status", "pending"))] for u in users]
                _emit({"users": users}, args.json, ("Pending Users", ["ID", "Username", "Status"], rows))
                return 0
            if args.users_cmd == "approve":
                _emit(client.post("/api/users/approve", {"id": args.user_id}), args.json)
                return 0
            if args.users_cmd == "reject":
                _emit(client.delete("/api/users", {"id": args.user_id}), args.json)
                return 0

    except EasyCloudError as exc:
        if args.json:
            _emit({"ok": False, "error": str(exc), "status_code": exc.status_code}, as_json=True)
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
