"""Styled interactive TUI, fuzzy search, and colored status tables with stdlib fallback."""

from __future__ import annotations

import io
from typing import Any, Callable

from easycloud_cli.client import EasyCloudClient, EasyCloudError
from easycloud_cli.preflight import run_doctor

try:
    from rich.console import Console
    from rich.panel import Panel
    from rich.table import Table

    HAS_RICH = True
except ImportError:  # pragma: no cover
    Console = None  # type: ignore[assignment]
    Panel = None  # type: ignore[assignment]
    Table = None  # type: ignore[assignment]
    HAS_RICH = False

ANSI_RESET = "\033[0m"
ANSI_BOLD = "\033[1m"
ANSI_CYAN = "\033[36m"
ANSI_GREEN = "\033[32m"
ANSI_YELLOW = "\033[33m"
ANSI_RED = "\033[31m"
ANSI_DIM = "\033[2m"


def fuzzy_score(query: str, text: str) -> int:
    """Return a positive fuzzy match score (higher is better), or 0 if no match."""
    q = query.strip().lower()
    t = text.lower()
    if not q:
        return 1
    if q in t:
        return 100 + (50 if t.startswith(q) else 0) - len(t)
    qi = 0
    score = 0
    last_idx = -1
    for idx, ch in enumerate(t):
        if qi < len(q) and ch == q[qi]:
            score += 10 if last_idx == idx - 1 else 3
            last_idx = idx
            qi += 1
    return score if qi == len(q) else 0


def fuzzy_filter(
    query: str,
    items: list[dict[str, Any]],
    keys: tuple[str, ...] = ("name", "display_name", "repo", "domain", "id"),
) -> list[dict[str, Any]]:
    """Filter and sort dict items by best fuzzy score across specified keys."""
    if not query.strip():
        return list(items)
    scored: list[tuple[int, dict[str, Any]]] = []
    for item in items:
        best = 0
        for key in keys:
            val = item.get(key)
            if val:
                best = max(best, fuzzy_score(query, str(val)))
        if best > 0:
            scored.append((best, item))
    scored.sort(key=lambda pair: pair[0], reverse=True)
    return [item for _, item in scored]


def color_status(status: str, use_rich: bool = HAS_RICH) -> str:
    """Format a status string with color tags (Rich markup or ANSI)."""
    s = str(status or "unknown").lower()
    if s in {"ok", "running", "active", "ready", "deployed", "approved", "true"}:
        return f"[green]{status}[/green]" if use_rich else f"{ANSI_GREEN}{status}{ANSI_RESET}"
    if s in {"warn", "warning", "pending", "configured", "building"}:
        return f"[yellow]{status}[/yellow]" if use_rich else f"{ANSI_YELLOW}{status}{ANSI_RESET}"
    if s in {"fail", "error", "stopped", "down", "rejected", "false"}:
        return f"[red]{status}[/red]" if use_rich else f"{ANSI_RED}{status}{ANSI_RESET}"
    return str(status)


def render_table(
    title: str,
    columns: list[str],
    rows: list[list[str]],
    use_rich: bool | None = None,
) -> str:
    """Render a styled table using Rich if available, or clean ANSI/stdlib fallback."""
    rich_mode = HAS_RICH if use_rich is None else (use_rich and HAS_RICH)
    if rich_mode and Console is not None and Table is not None:
        buf = io.StringIO()
        console = Console(file=buf, force_terminal=False, color_system=None, width=100)
        table = Table(title=title, show_header=True, header_style="bold cyan")
        for col in columns:
            table.add_column(col)
        for row in rows:
            table.add_row(*[str(c) for c in row])
        console.print(table)
        return buf.getvalue()

    # Clean ANSI/stdlib fallback
    widths = [len(c) for c in columns]
    for row in rows:
        for i, cell in enumerate(row):
            if i < len(widths):
                widths[i] = max(widths[i], len(str(cell)))

    lines = [f"{ANSI_BOLD}{ANSI_CYAN}=== {title} ==={ANSI_RESET}"]
    header = "  ".join(str(c).ljust(widths[i]) for i, c in enumerate(columns))
    sep = "  ".join("-" * widths[i] for i in range(len(columns)))
    lines.append(f"{ANSI_BOLD}{header}{ANSI_RESET}")
    lines.append(f"{ANSI_DIM}{sep}{ANSI_RESET}")
    for row in rows:
        padded = "  ".join(
            str(row[i] if i < len(row) else "").ljust(widths[i])
            for i in range(len(columns))
        )
        lines.append(padded)
    return "\n".join(lines) + "\n"


def render_banner(use_rich: bool | None = None) -> str:
    """Render EasyCloud CLI header banner."""
    rich_mode = HAS_RICH if use_rich is None else (use_rich and HAS_RICH)
    if rich_mode and Console is not None and Panel is not None:
        buf = io.StringIO()
        console = Console(file=buf, force_terminal=False, color_system=None, width=80)
        console.print(
            Panel.fit(
                "[bold cyan]EasyCloud CLI[/bold cyan]  •  Smart Terminal Control Plane",
                border_style="cyan",
            )
        )
        return buf.getvalue()
    return f"{ANSI_BOLD}{ANSI_CYAN}EasyCloud CLI{ANSI_RESET} - Smart Terminal Control Plane\n"


def run_interactive_menu(
    client: EasyCloudClient,
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], None] = print,
    use_rich: bool | None = None,
) -> int:
    """Interactive terminal menu when `easycloud` is invoked with no arguments."""
    output_fn(render_banner(use_rich=use_rich))
    menu_items = [
        ("1", "List / Fuzzy-Search Apps"),
        ("2", "Doctor Diagnostics"),
        ("3", "Service Status"),
        ("4", "Workflows"),
        ("5", "APK / Build Artifacts"),
        ("6", "Whoami / Connection Info"),
        ("0", "Exit"),
    ]
    while True:
        output_fn("\nSelect an option:")
        for key, label in menu_items:
            output_fn(f"  [{key}] {label}")
        try:
            choice = input_fn("easycloud> ").strip()
        except (EOFError, KeyboardInterrupt):
            output_fn("\nGoodbye.")
            return 0

        if choice in {"0", "q", "quit", "exit"}:
            output_fn("Goodbye.")
            return 0

        try:
            if choice == "1":
                query = input_fn("Filter apps (blank for all): ").strip()
                res = client.get("/api/apps")
                apps = fuzzy_filter(query, res.get("apps", []))
                rows = [
                    [
                        str(a.get("id", "")),
                        str(a.get("name", "")),
                        str(a.get("target_type", "")),
                        str(a.get("domain", "")),
                        str(a.get("status", "configured")),
                    ]
                    for a in apps
                ]
                output_fn(render_table("Apps", ["ID", "Name", "Target", "Domain", "Status"], rows, use_rich=use_rich))
            elif choice == "2":
                diag = run_doctor(client)
                rows = [
                    [c.get("name", ""), c.get("status", ""), c.get("message", ""), c.get("fix") or "-"]
                    for c in diag.get("checks", [])
                ]
                output_fn(render_table("EasyCloud Doctor", ["Check", "Status", "Message", "Fix"], rows, use_rich=use_rich))
            elif choice == "3":
                status = client.get("/api/status")
                rows = [[str(k), str(v)] for k, v in status.items() if not isinstance(v, (dict, list))]
                output_fn(render_table("Cluster & Host Status", ["Metric", "Value"], rows, use_rich=use_rich))
            elif choice == "4":
                wfs = client.get("/api/automation/workflows").get("workflows", [])
                rows = [[str(w.get("id", "")), str(w.get("name", "")), str(w.get("type", "kestra"))] for w in wfs]
                output_fn(render_table("Workflows", ["ID", "Name", "Type"], rows, use_rich=use_rich))
            elif choice == "5":
                arts = client.get("/api/artifacts")
                rows = [[str(a.get("name", "")), str(a.get("size", 0)), "local"] for a in arts.get("local", [])]
                output_fn(render_table("Build Artifacts / APKs", ["File", "Size", "Source"], rows, use_rich=use_rich))
            elif choice == "6":
                info = client.whoami()
                rows = [[str(k), str(v)] for k, v in info.items()]
                output_fn(render_table("Connection Info", ["Key", "Value"], rows, use_rich=use_rich))
            else:
                output_fn("Invalid selection. Choose 0-6.")
        except EasyCloudError as exc:
            output_fn(f"Error: {exc}")
