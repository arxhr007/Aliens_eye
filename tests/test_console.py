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
