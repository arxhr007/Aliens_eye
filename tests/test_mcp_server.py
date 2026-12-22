"""The MCP server: short answers for agents, the complete report on disk."""

import json

import pytest

from aliens_eye import api, mcp_server
from aliens_eye.core.exporter import safe_stem
from aliens_eye.core.report import summarize_report


def report(username="alice"):
    def row(status, confidence, **profile):
        return {"status": status, "confidence": confidence, "url": f"https://x.example/{username}", "code": 200,
                "final_url": "", "response_time": 0.1,
                "ai_analysis": {"signals": {"profile": profile}, "features": dict.fromkeys(map(str, range(50)), 0.0)}}

    return {
        "scan_summary": {"base_username": username, "scan_level": "basic", "timestamp": "20261222_120000"},
        "variations": {username: {"sites": {
            "low": row("Found", 65), "high": row("Found", 95, name="Alice", name_from_profile=True, bio="b" * 500),
            "unsure": row("Maybe", 50), "nobody": row("Not Found", 90),
        }}},
    }


def test_a_summary_lists_the_hits_most_certain_first():
    summary = summarize_report(report())
    assert [row["site"] for row in summary["profiles"]] == ["high", "low"]
    assert summary["profiles"][0]["name"] == "Alice" and len(summary["profiles"][0]["bio"]) == 200
    assert summary["counts"] == {"Found": 2, "Maybe": 1, "Not Found": 1}
    assert summarize_report(report(), limit=1)["not_listed"] == 1
    assert [row["site"] for row in summarize_report(report(), include_maybe=True)["profiles"]] == ["high", "low", "unsure"]


def test_a_username_cannot_choose_where_its_report_is_written(tmp_path, monkeypatch):
    monkeypatch.setattr(api, "_cache_root", lambda: tmp_path)
    path = mcp_server._save(report("../../evil"))
    assert path.parent == tmp_path / "api"
    assert safe_stem("alice_basic_1") == "alice_basic_1"


@pytest.fixture
def server(tmp_path, monkeypatch):
    pytest.importorskip("mcp")
    monkeypatch.setattr(api, "_cache_root", lambda: tmp_path)
    seen = {}

    async def fake_scan(username, level, **kwargs):
        seen.update(kwargs)
        for _ in kwargs["sites"]:
            await kwargs["on_result"](username, {})
        return report(username)

    monkeypatch.setattr(api, "scan", fake_scan)
    mcp = mcp_server.build_server()
    mcp.seen = seen
    return mcp


async def call(mcp, tool, **arguments):
    """Call a tool the way a client does: over a session, whichever SDK version is installed."""
    try:
        from mcp import Client
    except ImportError:
        from mcp.shared.memory import create_connected_server_and_client_session

        async with create_connected_server_and_client_session(mcp._mcp_server) as session:
            result = await session.call_tool(tool, arguments)
    else:
        async with Client(mcp) as session:
            result = await session.call_tool(tool, arguments)
    return json.loads(result.content[0].text)


async def test_an_agent_scans_named_sites_and_reads_the_rest_from_the_saved_report(server):
    answer = await call(server, "scan_username", username="alice", sites_like=["github"])
    assert [row["site"] for row in answer["profiles"]] == ["high", "low"]
    assert all("github" in name.lower() for name in server.seen["sites"])
    assert len(json.dumps(answer)) < 1500
    detail = await call(server, "read_report", path=answer["report_path"], site="High")
    assert detail["results"]["alice"]["confidence"] == 95
    clusters = await call(server, "correlate", path=answer["report_path"])
    assert "profiles" not in clusters and "clusters" in clusters


async def test_bad_arguments_are_named(server):
    assert "2 characters" in (await call(server, "scan_username", username="a"))["error"]
    assert "level" in (await call(server, "scan_username", username="alice", level="huge"))["error"]
    assert "no site" in (await call(server, "scan_username", username="alice", sites_like=["zzzznope"]))["error"]
    assert "not in this report" not in (await call(server, "read_report", path="missing.json"))["error"]
