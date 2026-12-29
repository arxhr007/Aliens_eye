"""What a finished scan prints."""

import io

from rich.console import Console

from aliens_eye.utils.console import ScanView


def printed(results, **options):
    out = io.StringIO()
    ScanView(Console(file=out, width=160)).render_results(results, **options)
    return out.getvalue()


ROWS = [
    {"site": "github", "status": "Found", "confidence": 90, "url": "https://github.example/a"},
    {"site": "vague", "status": "Maybe", "confidence": 50, "url": "https://vague.example/a"},
    {"site": "none", "status": "Not Found", "confidence": 90, "url": "https://none.example/a"},
]


def test_maybe_results_are_counted_not_listed():
    text = printed(ROWS)
    assert "github" in text and "vague" not in text
    assert "1 more site(s) gave no clear answer" in text and "--show-maybe" in text


def test_show_maybe_lists_them():
    text = printed(ROWS, show_maybe=True)
    assert "vague" in text and "none.example" not in text and "--show-maybe" not in text


def test_maybe_results_are_mentioned_when_nothing_was_found():
    text = printed(ROWS[1:])
    assert "No profiles found" in text and "1 more site(s)" in text


BLOCKED = {
    "site": "walled", "status": "Maybe", "confidence": 50, "url": "https://walled.example/a", "code": 403,
    "response_time": 0.1,
    "ai_analysis": {"explanation": {"schema_version": 1, "final": {"override_reason": "bot_wall"}}},
}


def test_sites_that_refused_are_counted_apart():
    text = printed([*ROWS, BLOCKED])
    assert "1 more site(s) gave no clear answer" in text and "1 refused to answer (Blocked)" in text
    listed = printed([BLOCKED, *ROWS], show_maybe=True)
    assert listed.index("vague") < listed.index("walled") and "Blocked" in listed
    out = io.StringIO()
    ScanView(Console(file=out, width=160)).render_summary([*ROWS, BLOCKED], 1.0)
    assert "Maybe: 1 " in out.getvalue() and "Blocked: 1 " in out.getvalue() and "Errors: 0" in out.getvalue()


def test_reports_name_refusals_and_keep_the_status_for_programs(tmp_path):
    from aliens_eye.core.exporter import ResultsExporter
    from aliens_eye.core.report import summarize_report

    rows = [{"code": 200, "response_time": 0.1, "ai_analysis": {}, **row} for row in [*ROWS, BLOCKED]]
    report = ResultsExporter(tmp_path).report_dict("a", "basic", {"a": rows})
    info = report["variations"]["a"]
    assert info["scan_info"]["maybe"] == 2 and info["scan_info"]["blocked"] == 1
    assert info["sites"]["walled"]["status"] == "Maybe"
    assert summarize_report(report)["counts"] == {"Found": 1, "Maybe": 1, "Not Found": 1, "Blocked": 1}
    ResultsExporter(tmp_path)._write_markdown(tmp_path / "r.md", report)
    text = (tmp_path / "r.md").read_text(encoding="utf-8")
    assert "Maybe: 1 | Blocked: 1" in text and "| walled | Blocked |" in text
