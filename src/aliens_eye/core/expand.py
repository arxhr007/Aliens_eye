"""Follow a profile to the owner's other accounts.

A profile leads to other usernames in two ways, and they are not worth the same:

* **own**: the owner lists the account as theirs, in a website field, a verified
  ``rel="me"`` link or structured data. These may be searched automatically.
* **mention**: a name or address in the bio. "Photo by @bob" is about somebody
  else, so these are reported as suggestions and never searched on their own.

Only Found profiles are read: a Maybe may not be a profile at all.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from functools import lru_cache
from typing import Any

_HANDLE_RE = re.compile(r"(?<![\w@./])@([A-Za-z0-9_.]{2,30})(?![\w@])")
_URL_RE = re.compile(r"https?://[^\s\"'<>)]+", re.IGNORECASE)

#: Most new usernames one scan searches. Each is a scan of every site.
DEFAULT_LIMIT = 5
#: Most leads a report lists.
MAX_LEADS = 100


@lru_cache(maxsize=1)
def _catalogue() -> tuple[tuple[str, str], ...]:
    from .config import DEFAULT_CATALOG
    from .scanner import load_sites_data

    return tuple(sorted(load_sites_data(catalog=DEFAULT_CATALOG).items()))


def _profile_from_url(url: str):
    """The ``(site, username)`` a link points at, for any site in the catalogue.

    The link is matched against every catalogue template (see ``core.urlmatch``),
    so ``linkedin.com/in/<user>`` or ``<user>.tumblr.com`` are understood and
    ``github.com/<user>/<repo>`` is correctly not taken for a profile.
    """
    from .urlmatch import matcher_for

    matches = matcher_for(dict(_catalogue())).match(url)
    return matches[0] if matches else None


def is_catalogue_host(url: str) -> bool:
    """Whether a link goes to a site of the catalogue, whichever page of it."""
    from .urlmatch import matcher_for

    return matcher_for(dict(_catalogue())).knows_host(url)


def _username_from_url(url: str) -> str | None:
    match = _profile_from_url(url)
    return match.username if match else None


def find_leads(all_results: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """Usernames the Found profiles lead to that were not searched, own accounts first.

    Each lead is ``{"username", "kind", "site", "url", "source", "via"}``.
    ``via`` lists the profiles it came from, as ``{"username", "site", "url"}``.
    """
    searched = {name.casefold() for name in all_results}
    leads: dict[str, dict[str, Any]] = {}

    def add(username: str, kind: str, site: str, url: str, source: str, item: dict, via: str) -> None:
        username = username.strip(". ")
        key = username.casefold()
        if len(username) < 2 or key in searched:
            return
        lead = leads.get(key)
        if lead is None or (kind == "own" and lead["kind"] != "own"):
            origins = lead["via"] if lead else []
            lead = leads[key] = {
                "username": username, "kind": kind, "site": site, "url": url, "source": source, "via": origins,
            }
        origin = {"username": via, "site": item.get("site", ""), "url": item.get("url", "")}
        if origin not in lead["via"]:
            lead["via"].append(origin)

    for username, results in all_results.items():
        for item in results:
            if item.get("status") != "Found":
                continue
            profile = ((item.get("ai_analysis") or {}).get("signals") or {}).get("profile") or {}
            for link in profile.get("links") or []:
                match = _profile_from_url(link["url"])
                if match:
                    kind = "own" if link.get("own") else "mention"
                    add(match.username, kind, match.site, link["url"], link.get("source", ""), item, username)
            bio = profile.get("bio") or ""
            for url in _URL_RE.findall(bio):
                match = _profile_from_url(url.rstrip(".,;:!?"))
                if match:
                    add(match.username, "mention", match.site, url, "bio", item, username)
            for handle in _HANDLE_RE.findall(bio):
                add(handle, "mention", "", "", "bio", item, username)
    ranked = sorted(leads.values(), key=lambda lead: (lead["kind"] != "own", -len(lead["via"]), lead["username"].casefold()))
    return ranked[:MAX_LEADS]


def describe_lead(lead: dict[str, Any]) -> str:
    """Why a username is listed: ``linked as their own account from github``."""
    sites = [origin["site"] for origin in lead.get("via", [])]
    named = ", ".join(sites[:3]) + (f" and {len(sites) - 3} more" if len(sites) > 3 else "")
    how = "linked as their own account from" if lead.get("kind") == "own" else "mentioned in the bio on"
    return f"{how} {named}"


async def follow_links(
    scanner, all_results: dict[str, list[dict[str, Any]]], depth: int, limit: int = DEFAULT_LIMIT,
    on_hop: Callable[[int, list[dict[str, Any]]], None] | None = None,
) -> list[dict[str, Any]]:
    """Search the owner's other accounts, and theirs, up to ``depth`` steps away.

    Adds each new username to ``all_results`` and returns the leads that were
    followed. ``limit`` caps them over all steps together.
    """
    followed: list[dict[str, Any]] = []
    for hop in range(1, depth + 1):
        room = limit - len(followed)
        batch = [lead for lead in find_leads(all_results) if lead["kind"] == "own"][:max(0, room)]
        if not batch:
            break
        if on_hop is not None:
            on_hop(hop, batch)
        for lead in batch:
            all_results[lead["username"]] = await scanner.scan_all_sites(lead["username"])
            followed.append({**lead, "searched": True})
    return followed


def report_leads(
    all_results: dict[str, list[dict[str, Any]]], followed: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """The ``leads`` block of a report: what was followed, then what was not."""
    return [*(followed or []), *({**lead, "searched": False} for lead in find_leads(all_results))]
