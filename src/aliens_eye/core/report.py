"""Shared helpers for loading and comparing saved scan reports.

A report is the JSON structure written by :class:`ResultsExporter`
(``{"scan_summary": ..., "variations": {v: {"sites": {s: {...}}}}}``). These
helpers are the single place that knows that shape, reused by watch mode, the
``diff`` command, and anything else that consumes prior results from disk.
"""

from __future__ import annotations

import json
import math
import unicodedata
from pathlib import Path
from typing import Any

from .profile import DETAIL_FIELDS


class ReportError(ValueError):
    """Raised when a file is not a recognizable Aliens Eye report."""


def load_report(path: str | Path) -> dict[str, Any]:
    """Load and validate a saved report JSON. Raises ReportError on bad input."""
    p = Path(path)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ReportError(f"File not found: {p}") from exc
    except (OSError, ValueError) as exc:
        raise ReportError(f"Invalid JSON file: {p}") from exc
    validate_report(data)
    return data


def validate_report(data: Any) -> None:
    def mapping(value):
        if not isinstance(value, dict):
            raise ReportError("Unrecognized results file: expected nested report objects.")
        return value

    root = mapping(data)
    if "variations" not in root:
        raise ReportError("Unrecognized results file: missing variations.")
    mapping(root.get("scan_summary", {}))
    leads = root.get("leads", [])
    if not isinstance(leads, list) or any(not isinstance(mapping(lead).get("username"), str) for lead in leads):
        raise ReportError("Invalid leads.")
    for block in mapping(root["variations"]).values():
        mapping(block)
        mapping(block.get("scan_info", {}))
        for info in mapping(block.get("sites", {})).values():
            mapping(info)
            for field in ("status", "url", "final_url"):
                if field in info and not isinstance(info[field], str):
                    raise ReportError(f"Invalid result field: {field}.")
            for field in ("confidence", "code", "response_time"):
                if field in info and (
                    type(info[field]) not in (int, float) or not math.isfinite(info[field])
                ):
                    raise ReportError(f"Invalid numeric result field: {field}.")
            analysis = mapping(info.get("ai_analysis", {}))
            signals = mapping(analysis.get("signals", {}))
            samples = signals.get("meta_samples", [])
            if not isinstance(samples, list) or any(not isinstance(s, str) for s in samples):
                raise ReportError("Invalid metadata samples.")
            profile = mapping(signals.get("profile", {}))
            for field in ("name", "bio", "avatar"):
                if field in profile and not isinstance(profile[field], str):
                    raise ReportError(f"Invalid profile field: {field}.")
            if "name_from_profile" in profile and type(profile["name_from_profile"]) is not bool:
                raise ReportError("Invalid profile name provenance.")
            mapping(profile.get("field_sources", {}))
            for field, value in mapping(profile.get("details", {})).items():
                if field not in DETAIL_FIELDS or type(value) not in (str, int):
                    raise ReportError(f"Invalid profile detail: {field}.")
            links = profile.get("links", [])
            if not isinstance(links, list) or any(not isinstance(mapping(link).get("url"), str) for link in links):
                raise ReportError("Invalid profile links.")
            if "explanation" in analysis:
                explanation = mapping(analysis["explanation"])
                checks = mapping(explanation.get("checks", {}))
                for check in checks.values():
                    mapping(check)
                if explanation.get("detector") is not None:
                    mapping(explanation["detector"])


def iter_sites(report: dict[str, Any]):
    """Yield ``(variation, site, site_info)`` triples from a report dict."""
    for variation, block in report.get("variations", {}).items():
        for site, info in (block.get("sites", {}) or {}).items():
            yield variation, site, info


def summarize_report(report: dict[str, Any], limit: int = 200, include_maybe: bool = False) -> dict[str, Any]:
    """The part of a report worth reading first: who was found where, and the counts.

    Most certain first. ``not_listed`` counts the profiles left out by ``limit``.
    """
    from .explain import is_blocked_result

    counts: dict[str, int] = {}
    rows = []
    for variation, site, info in iter_sites(report):
        status = "Blocked" if is_blocked_result(info) else info.get("status", "")
        counts[status] = counts.get(status, 0) + 1
        if status == "Found" or (include_maybe and status == "Maybe"):
            profile = ((info.get("ai_analysis") or {}).get("signals") or {}).get("profile") or {}
            row = {
                "username": variation, "site": site, "status": status,
                "confidence": info.get("confidence", 0), "url": info.get("url", ""),
            }
            if profile.get("name_from_profile") and profile.get("name"):
                row["name"] = profile["name"]
            if profile.get("bio"):
                row["bio"] = profile["bio"][:200]
            row.update(profile.get("details") or {})
            own = [link["url"] for link in profile.get("links") or [] if link.get("own")]
            if own:
                row["own_links"] = own
            rows.append(row)
    rows.sort(key=lambda row: (row["status"] != "Found", -row["confidence"], row["site"]))
    limit = max(0, limit)
    summary = report.get("scan_summary", {})
    result = {
        "username": summary.get("base_username", ""), "level": summary.get("scan_level", ""),
        "counts": counts, "profiles": rows[:limit], "not_listed": max(0, len(rows) - limit),
    }
    if report.get("leads"):
        result["leads"] = report["leads"][:20]
    return result


def found_keys(report: dict[str, Any]) -> set[str]:
    """Set of ``variation:site`` keys with status ``Found`` in a report."""
    return {
        f"{variation}:{site}"
        for variation, site, info in iter_sites(report)
        if info.get("status") == "Found"
    }


def status_map(report: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Map ``variation:site`` -> ``{status, confidence, url}`` for every site."""
    result: dict[str, dict[str, Any]] = {}
    for variation, site, info in iter_sites(report):
        result[f"{variation}:{site}"] = {
            "status": info.get("status", ""),
            "confidence": info.get("confidence", 0),
            "url": info.get("url", ""),
        }
    return result


def diff_reports(old: dict[str, Any], new: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """Compare two reports.

    Returns ``new`` / ``gone`` (Found membership changes) and ``changed``
    (status or confidence moved for a key present in both).
    """
    validate_report(old)
    validate_report(new)
    old_found = found_keys(old)
    new_found = found_keys(new)
    old_map = status_map(old)
    new_map = status_map(new)

    changed: list[dict[str, Any]] = []
    for key in sorted(set(old_map) & set(new_map)):
        before, after = old_map[key], new_map[key]
        if before["status"] != after["status"] or before["confidence"] != after["confidence"]:
            changed.append({"key": key, "before": before, "after": after})

    return {
        "new": [{"key": k, "url": new_map.get(k, {}).get("url", "")} for k in sorted(new_found - old_found)],
        "gone": [{"key": k, "url": old_map.get(k, {}).get("url", "")} for k in sorted(old_found - new_found)],
        "changed": changed,
        "profile_changes": compare_profiles(old, new),
    }


PROFILE_FIELDS = ("name", "bio", "avatar")
_PROFILE_SOURCES = {
    "name": {"opengraph", "json_ld", "site_selector", "site_api"},
    "bio": {"opengraph", "meta_description", "site_selector", "site_api"},
    "avatar": {"opengraph", "json_ld", "site_selector", "site_api"},
}


def profile_snapshot(info: dict[str, Any]) -> dict[str, dict[str, str]]:
    profile = (info.get("ai_analysis") or {}).get("signals", {}).get("profile") or {}
    sources = profile.get("field_sources") or {}
    snapshot = {}
    for field in PROFILE_FIELDS:
        value, source = profile.get(field), sources.get(field)
        if not isinstance(value, str) or not isinstance(source, str) or source not in _PROFILE_SOURCES[field]:
            continue
        if field == "name" and not profile.get("name_from_profile"):
            continue
        value = value.strip() if field == "avatar" else " ".join(unicodedata.normalize("NFC", value).split())
        if value:
            snapshot[field] = {"value": value, "source": source}
    return snapshot


def observation(info: dict[str, Any]) -> dict[str, Any]:
    from .scanner import _looks_like_bot_wall

    code, status = info.get("code", 0), info.get("status")
    analysis = info.get("ai_analysis") or {}
    signals = analysis.get("signals") or {}
    checks = (analysis.get("explanation") or {}).get("checks") or {}
    blocked = _looks_like_bot_wall(signals) or checks.get("bot_wall", {}).get("outcome") == "detected"
    unavailable = (
        blocked or bool(analysis.get("error"))
        or checks.get("http", {}).get("outcome") == "unavailable"
        or type(code) is not int
    )
    kind = "unavailable"
    rule = analysis.get("rule") or {}
    explicit_absence = (
        rule.get("verdict") == "Not Found" and rule.get("strength") == "explicit"
        and bool(rule.get("absence_matches")) and not rule.get("presence_matches")
    )
    if not unavailable:
        if status == "Found" and 200 <= code < 400:
            kind = "found"
        elif status == "Not Found" and (code in (404, 410) or 200 <= code < 300 and explicit_absence):
            kind = "absent"
    return {"kind": kind, "profile": profile_snapshot(info) if kind == "found" else {}}


def profile_change(key: str, field: str, before: dict, after: dict) -> dict[str, str] | None:
    if before["source"] != after["source"] or before["value"] == after["value"]:
        return None
    return {
        "key": key, "field": field, "before": before["value"], "after": after["value"],
        "source": after["source"], "type": "avatar_url_changed" if field == "avatar" else f"{field}_changed",
    }


def compare_profiles(old: dict[str, Any], new: dict[str, Any]) -> list[dict[str, str]]:
    before = {f"{v}:{s}": observation(info) for v, s, info in iter_sites(old)}
    after = {f"{v}:{s}": observation(info) for v, s, info in iter_sites(new)}
    changes = []
    for key in sorted(before.keys() & after.keys()):
        a, b = before[key], after[key]
        if a["kind"] != "found" or b["kind"] != "found":
            continue
        for field in PROFILE_FIELDS:
            if field in a["profile"] and field in b["profile"]:
                change = profile_change(key, field, a["profile"][field], b["profile"][field])
                if change:
                    changes.append(change)
    return changes
