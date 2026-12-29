"""MCP server exposing Aliens Eye as tools for LLM agents (optional ``[serve]`` extra: mcp).

Runs over stdio and exposes:
- ``scan_username`` — scan a username, return the profiles found and the counts
- ``read_report`` — the same view of a saved report, or everything about one site in it
- ``correlate`` — cluster the profiles of a saved report that look like one person

A full scan's report is tens of megabytes, far more than an agent can read. The
tools therefore return a short view and the path of the complete report on disk.

Start it with ``aliens_eye serve`` and point an MCP client (e.g. Claude) at the
command.
"""

# No ``from __future__ import annotations`` here: the SDK reads the tools' type
# hints, and the context class is only known once the SDK has been imported.

import json
from pathlib import Path
from typing import Any

LEVELS = {"basic", "intermediate", "advanced"}


def _sdk() -> tuple[Any, Any]:
    """The server and context classes, from version 2 of the ``mcp`` package or version 1."""
    try:
        from mcp.server.mcpserver import Context, MCPServer

        return MCPServer, Context
    except ImportError:
        from mcp.server.fastmcp import Context, FastMCP

        return FastMCP, Context


async def _run_scan(
    username: str, level: str, sites: str | None, no_ml: bool,
    only: list[str] | None = None, on_result=None,
) -> dict[str, Any]:
    from aliens_eye import api

    # stdio carries the MCP protocol, so nothing may reach stdout.
    return await api.scan(
        username,
        level,
        sites=_choose_sites(sites, only),
        use_ml=not no_ml,
        quiet=True,
        on_result=on_result,
    )


def _choose_sites(sites: str | None, only: list[str] | None) -> dict[str, str]:
    from aliens_eye import api
    from aliens_eye.core.scanner import filter_sites

    return filter_sites(api.load_sites(path=Path(sites) if sites else None), only or None)


def _save(report: dict[str, Any]) -> Path:
    """Write the complete report where ``read_report`` and ``correlate`` can load it."""
    from aliens_eye.api import _cache_root
    from aliens_eye.core.exporter import safe_stem

    summary = report["scan_summary"]
    folder = _cache_root() / "api"
    folder.mkdir(parents=True, exist_ok=True)
    stem = safe_stem(f"{summary['base_username']}_{summary['scan_level']}_{summary['timestamp']}")
    path = folder / f"{stem}.json"
    path.write_text(json.dumps(report, separators=(",", ":")), encoding="utf-8")
    return path


def build_server(sites: str | None = None, no_ml: bool = False):
    """The MCP server with its tools registered. Raises ImportError without the mcp package."""
    server_class, context_class = _sdk()
    mcp = server_class("aliens-eye")

    @mcp.tool()
    async def scan_username(
        username: str,
        ctx: context_class,
        level: str = "basic",
        sites_like: list[str] | None = None,
        include_maybe: bool = False,
        limit: int = 200,
    ) -> dict[str, Any]:
        """Find the profiles a username has across 8,000+ sites.

        A scan of every site takes several minutes; name the sites when only a few
        matter. Returns the profiles found, most certain first, the counts, and
        report_path, the complete report for read_report and correlate.

        level: basic (the name as given), intermediate or advanced (also variations; slow).
        sites_like: scan only sites whose name contains one of these, e.g. ["github", "reddit"].
        include_maybe: also list the unclear pages worth opening by hand.
        limit: most profiles to list.
        """
        from aliens_eye.core.report import summarize_report
        from aliens_eye.core.variations import generate_username_variations

        username = username.strip()
        if len(username) < 2:
            return {"error": "username must be at least 2 characters"}
        if level not in LEVELS:
            return {"error": f"level must be one of {', '.join(sorted(LEVELS))}"}
        chosen = _choose_sites(sites, sites_like)
        if not chosen:
            return {"error": "no site name contains any of the given names"}
        total = len(chosen) * len(generate_username_variations(username, level))
        step = max(1, total // 100)
        done = 0

        async def progress(_username: str, _result: dict[str, Any]) -> None:
            nonlocal done
            done += 1
            if done % step == 0 or done == total:
                await ctx.report_progress(done, total)

        report = await _run_scan(username, level, sites, no_ml, sites_like, progress)
        return {**summarize_report(report, limit, include_maybe), "report_path": str(_save(report))}

    @mcp.tool()
    def read_report(
        path: str, site: str | None = None, include_maybe: bool = False, limit: int = 200,
    ) -> dict[str, Any]:
        """Read a saved Aliens Eye report: the profiles found, or with site, everything recorded about that site."""
        from aliens_eye.core.report import ReportError, iter_sites, load_report, summarize_report

        try:
            report = load_report(path)
        except ReportError as exc:
            return {"error": str(exc)}
        if site is None:
            return summarize_report(report, limit, include_maybe)
        rows = {
            variation: info for variation, name, info in iter_sites(report)
            if name.casefold() == site.casefold()
        }
        return {"site": site, "results": rows} if rows else {"error": f"{site} is not in this report"}

    @mcp.tool()
    async def correlate(path: str, include_profiles: bool = False) -> dict[str, Any]:
        """Cluster the profiles of a saved report (report_path of a scan) that look like the same person."""
        from aliens_eye import api
        from aliens_eye.core.report import ReportError, load_report

        try:
            report = load_report(path)
        except ReportError as exc:
            return {"error": str(exc)}
        result = await api.correlate(report)
        if not include_profiles:
            result = {key: value for key, value in result.items() if key != "profiles"}
        return result

    return mcp


async def serve(args) -> None:
    from aliens_eye.utils.console import get_console, set_plain

    try:
        mcp = build_server(getattr(args, "sites", None), getattr(args, "no_ml", False))
    except ImportError:
        get_console().print(
            "[yellow]The MCP server needs the mcp package: pip install \"aliens-eye\\[serve]\"[/yellow]"
        )
        return

    # stdout carries the MCP protocol for the life of the process; route any
    # stray console output to stderr so nothing can corrupt the stream.
    set_plain(True, stderr=True)
    await mcp.run_stdio_async()
