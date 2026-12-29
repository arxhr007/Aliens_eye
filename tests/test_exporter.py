import csv
import json

import pytest

from aliens_eye.core.exporter import ResultsExporter


@pytest.fixture
def results():
    return {
        "alice": [
            {
                "site": "github",
                "url": "https://github.com/alice",
                "final_url": "https://github.com/alice",
                "status": "Found",
                "code": 200,
                "response_time": 0.5,
                "confidence": 95,
                "ai_analysis": {"method": "ml+heuristic"},
            },
            {
                "site": "reddit",
                "url": "https://reddit.com/user/alice",
                "final_url": "https://reddit.com/user/alice",
                "status": "Not Found",
                "code": 404,
                "response_time": 0.3,
                "confidence": 90,
                "ai_analysis": {},
            },
        ],
        "alice_": [
            {
                "site": "github",
                "url": "https://github.com/alice_",
                "final_url": "https://github.com/alice_",
                "status": "Maybe",
                "code": 200,
                "response_time": 0.4,
                "confidence": 60,
                "ai_analysis": {},
            },
        ],
    }


def test_save_all_formats(tmp_path, results):
    exporter = ResultsExporter(tmp_path)
    written = exporter.save_results("alice", "basic", results, ["all"])
    suffixes = {p.suffix for p in written}
    assert suffixes == {".json", ".csv", ".html", ".md"}
    for path in written:
        assert path.exists()


def test_json_structure(tmp_path, results):
    exporter = ResultsExporter(tmp_path)
    written = exporter.save_results("alice", "basic", results, ["json"])
    data = json.loads(written[0].read_text(encoding="utf-8"))
    summary = data["scan_summary"]
    assert summary["base_username"] == "alice"
    assert summary["total_variations"] == 2
    assert summary["total_sites_scanned"] == 3
    assert summary["total_found"] == 1
    assert summary["total_high_confidence"] == 1
    assert data["variations"]["alice"]["scan_info"]["found"] == 1
    assert data["variations"]["alice"]["scan_info"]["not_found"] == 1


def test_csv_rows(tmp_path, results):
    exporter = ResultsExporter(tmp_path)
    written = exporter.save_results("alice", "basic", results, ["csv"])
    rows = list(csv.DictReader(written[0].open(encoding="utf-8")))
    assert len(rows) == 3
    assert rows[0]["base_username"] == "alice"
    assert {r["variation"] for r in rows} == {"alice", "alice_"}


def test_markdown_contains_found_and_maybe_only(tmp_path, results):
    exporter = ResultsExporter(tmp_path)
    written = exporter.save_results("alice", "basic", results, ["md"])
    text = written[0].read_text(encoding="utf-8")
    assert "# Aliens Eye Report" in text
    assert "https://github.com/alice" in text
    assert "| github | Found | 95% |" in text
    assert "| reddit |" not in text
    assert "Not Found: 1" in text


def test_markdown_format_alias(tmp_path, results):
    exporter = ResultsExporter(tmp_path)
    written = exporter.save_results("alice", "basic", results, ["markdown"])
    assert written and written[0].suffix == ".md"


def test_html_contains_rows(tmp_path, results):
    exporter = ResultsExporter(tmp_path)
    written = exporter.save_results("alice", "basic", results, ["html"])
    text = written[0].read_text(encoding="utf-8")
    assert "<td>github</td>" in text
    assert "https://github.com/alice" in text


def scanned(site, status, **final):
    """A result as the scanner makes it, with the page evidence that fills a report."""
    return {
        "site": site, "url": f"https://{site}.example/a", "final_url": f"https://{site}.example/a", "status": status,
        "confidence": 80, "code": 200, "response_time": 0.1,
        "ai_analysis": {
            "method": "site rule", "features": {"http_200": 1.0}, "signals": {"title": "x" * 500},
            "site_definition": {"url": "u"}, "rule": {"verdict": status, "reason": "http_gone", "presence_matches": []},
            "explanation": {
                "schema_version": 1, "summary": "why", "reason_codes": ["http_gone"], "detector": {"a": 1},
                "checks": {
                    "http": {"outcome": "usable", "detail": None}, "bot_wall": {"outcome": "detected"},
                    "browser": {"outcome": "not_run"},
                },
                "final": final, "observed_signals": {"title": "x" * 500},
            },
        },
    }


def test_full_evidence_is_kept_only_for_results_worth_reading(tmp_path):
    from aliens_eye.core.explain import explanation_lines, shown_status
    from aliens_eye.core.report import observation

    rows = [
        scanned("hit", "Found"), scanned("open", "Maybe"), scanned("alike", "Maybe", undecided=True),
        scanned("gone", "Not Found"), scanned("walled", "Maybe", override_reason="bot_wall"),
    ]
    sites = ResultsExporter(tmp_path).report_dict("a", "basic", {"a": rows})["variations"]["a"]["sites"]
    kept = {name for name, info in sites.items() if "features" in info["ai_analysis"]}
    assert kept == {"hit", "open", "alike"}
    for row in rows:
        # What reads a report afterwards says the same about a brief entry as about a full one.
        info = sites[row["site"]]
        assert shown_status(info) == shown_status(row)
        assert observation(info)["kind"] == observation(row)["kind"]
        assert explanation_lines(info) == explanation_lines(row) or row["site"] in {"gone", "walled"}
    gone = sites["gone"]["ai_analysis"]
    assert gone["rule"] == {"verdict": "Not Found", "reason": "http_gone"}
    assert gone["explanation"]["summary"] == "why" and "observed_signals" not in gone["explanation"]
    assert "features" in rows[3]["ai_analysis"], "the results themselves stay whole"


def test_explain_keeps_the_evidence_of_every_site(tmp_path):
    rows = [scanned("gone", "Not Found")]
    sites = ResultsExporter(tmp_path, explain=True).report_dict("a", "basic", {"a": rows})["variations"]["a"]["sites"]
    assert sites["gone"]["ai_analysis"] == rows[0]["ai_analysis"]
