"""Rich-based terminal rendering for scans and reports."""

from __future__ import annotations

import sys
from typing import Any

from rich.console import Console
from rich.panel import Panel
from rich.progress import (
    BarColumn,
    MofNCompleteColumn,
    Progress,
    SpinnerColumn,
    TaskProgressColumn,
    TextColumn,
    TimeElapsedColumn,
)
from rich.table import Table
from rich.text import Text

from aliens_eye.core.explain import SHOWN_ORDER, count_shown, shown_status
from aliens_eye.core.profile import details_brief

_console: Console | None = None

UNDECIDED = "Can't tell"

STATUS_STYLES = {
    "Found": "bold green",
    "Maybe": "yellow",
    UNDECIDED: "dim yellow",
    "Blocked": "dim yellow",
    "Not Found": "red",
    "Error": "dim red",
    "Timeout": "dim red",
    "Unknown": "dim",
}


def get_console(plain: bool = False) -> Console:
    global _console
    if _console is None:
        no_color = plain or not sys.stdout.isatty()
        _console = Console(no_color=no_color, highlight=False)
    return _console


def set_plain(plain: bool, stderr: bool = False) -> None:
    global _console
    no_color = plain or not sys.stdout.isatty()
    # Route rich output to stderr so stdout can carry machine-readable JSON.
    _console = Console(no_color=no_color, highlight=False, stderr=stderr)


def status_text(status: str, confidence: int = 0) -> Text:
    style = STATUS_STYLES.get(status, "dim")
    label = f"{status} ({confidence}%)" if confidence > 0 else status
    return Text(label, style=style)


class ScanView:
    """Progress bar during a scan plus final result table and summary panel."""

    def __init__(self, console: Console | None = None) -> None:
        self.console = console or get_console()
        self._progress: Progress | None = None
        self._task_id = None
        self._found = 0

    def start(self, username: str, total: int) -> None:
        self._progress = Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            MofNCompleteColumn(),
            TaskProgressColumn(),
            TimeElapsedColumn(),
            TextColumn("[green]{task.fields[found]} found[/green]"),
            console=self.console,
            transient=False,
        )
        self._progress.start()
        self._task_id = self._progress.add_task(
            f"Scanning [bold yellow]{username}[/bold yellow]", total=total, found=0
        )

    def advance(self, status: str) -> None:
        """Count one finished site and its verdict."""
        self._found += status == "Found"
        if self._progress is not None and self._task_id is not None:
            self._progress.update(self._task_id, advance=1, found=self._found)

    def stop(self) -> None:
        if self._progress is not None:
            self._progress.stop()
            self._progress = None
            self._task_id = None

    def render_results(self, results: list[dict[str, Any]], show_maybe: bool = False) -> None:
        """The Found rows as a table, and how many sites gave no clear answer.

        A full scan leaves a thousand or more sites on Maybe, most of them sites
        that refused to answer or answer everybody alike; listed, they bury the hits.
        """
        counts = count_shown(results)
        maybe, alike, blocked = counts["Maybe"], counts[UNDECIDED], counts["Blocked"]
        shown = {"Found", "Maybe"} if show_maybe else {"Found"}
        interesting = [r for r in results if r["status"] in shown]
        interesting.sort(
            key=lambda r: (
                SHOWN_ORDER.get(shown_status(r), 9),
                -r.get("confidence", 0),
            )
        )
        if interesting:
            self.console.print(build_results_table(interesting))
        else:
            self.console.print("[dim]No profiles found.[/dim]")
        if (maybe or alike or blocked) and not show_maybe:
            unclear = [f"[yellow]{maybe:,} more site(s) worth checking by hand (Maybe).[/yellow]"] if maybe else []
            unclear += [f"[dim]{alike:,} answer any name this way (Can't tell).[/dim]"] if alike else []
            refused = [f"[dim]{blocked:,} refused to answer (Blocked).[/dim]"] if blocked else []
            self.console.print(
                " ".join(unclear + refused)
                + " [dim]They are in the saved report; --show-maybe lists them here.[/dim]"
            )

    def render_summary(self, results: list[dict[str, Any]], elapsed: float) -> None:
        counts = count_shown(results)
        errors = len(results) - sum(counts[status] for status in SHOWN_ORDER)
        body = (
            f"[bold green]Found: {counts['Found']}[/bold green]   "
            f"[yellow]Maybe: {counts['Maybe']}[/yellow]   "
            f"[dim]Can't tell: {counts[UNDECIDED]}[/dim]   "
            f"[dim]Blocked: {counts['Blocked']}[/dim]   "
            f"[red]Not Found: {counts['Not Found']}[/red]   "
            f"[dim]Errors: {errors}[/dim]\n"
            f"[blue]Scanned {len(results)} sites in {elapsed:.1f}s[/blue]"
        )
        self.console.print(Panel(body, title="Scan Summary", border_style="green"))


def render_leads(console: Console, leads: list[dict[str, Any]], limit: int = 10) -> None:
    """Usernames the found profiles lead to that this scan did not search."""
    from aliens_eye.core.expand import describe_lead

    own = [lead for lead in leads if lead["kind"] == "own"]
    mentioned = [lead for lead in leads if lead["kind"] != "own"]
    if own:
        console.print("[bold blue]Also theirs, by their own links:[/bold blue]")
    for lead in own[:limit]:
        console.print(Text.assemble("  ", (lead["username"], "yellow"), f"  {describe_lead(lead)}"))
    if own:
        console.print("[dim]  --recurse-depth 1 searches these too.[/dim]")
    if mentioned:
        console.print("[blue]Mentioned in bios, maybe somebody else:[/blue]")
        console.print(Text("  " + ", ".join(lead["username"] for lead in mentioned[:limit]), style="dim"))
    left = max(0, len(own) - limit) + max(0, len(mentioned) - limit)
    if left:
        console.print(f"[dim]  {left} more in the saved report.[/dim]")


def build_results_table(results: list[dict[str, Any]], title: str | None = None) -> Table:
    table = Table(title=title, header_style="bold blue", border_style="dim")
    table.add_column("Site", style="yellow", no_wrap=True)
    table.add_column("Status")
    table.add_column("HTTP", justify="center")
    table.add_column("Name", overflow="ellipsis", max_width=24)
    table.add_column("URL", overflow="fold")
    table.add_column("Time", justify="right")
    for r in results:
        code, shown = r.get("code", 0), shown_status(r) or "Unknown"
        profile = ((r.get("ai_analysis") or {}).get("signals") or {}).get("profile") or {}
        name, details = Text(str(profile.get("name", ""))[:24]), details_brief(profile)
        if details:
            name.append(f"\n{details}", style="dim")
        table.add_row(
            str(r.get("site", ""))[:30],
            status_text(shown, 0 if shown in {"Blocked", UNDECIDED} else r.get("confidence", 0)),
            Text(str(code), style="green" if code == 200 else "red"),
            name,
            r.get("url", ""),
            f"{r.get('response_time', 0):.2f}s",
        )
    return table


def render_explanations(console: Console, results: list[dict[str, Any]]) -> None:
    from aliens_eye.core.explain import explanation_lines

    for result in results:
        title = Text(f"{result.get('site', '')}: {result.get('status', 'Unknown')}")
        console.print(Panel(Text("\n".join(explanation_lines(result))), title=title))
