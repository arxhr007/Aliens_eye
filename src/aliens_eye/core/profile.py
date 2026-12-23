"""What a profile says about its owner, beyond name, bio and picture.

Two readers, one for a site's JSON answer and one for an HTML page, both giving

* ``details``: ``joined`` and ``last_seen`` (ISO dates), ``location``,
  ``website``, ``followers``, ``following``, ``posts``; only what was found.
* ``links``: ``[{"url", "source", "own"}]``, addresses the page presents as the
  owner's own. ``own`` is False until that is certain: a site puts its *own*
  social accounts on every page with the same markup, so links from HTML count
  only once :func:`confirm_links` has seen that a made-up user's page lacks them.

Everything is read from the response the scan already has. A value that could be
read two ways (``01/02/2020``, two different follower counts) is left out.
"""

from __future__ import annotations

import html
import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urljoin, urlsplit

from selectolax.lexbor import LexborHTMLParser

#: Details in the order they are shown.
DETAIL_FIELDS = ("joined", "last_seen", "location", "website", "followers", "following", "posts")
_COUNTS = ("followers", "following", "posts")

_JSON_KEYS = {
    "joined": (
        "created_at", "createdAt", "created_time", "createdOn", "created_utc", "created", "registration",
        "registration_date", "registered_at", "registered", "joined_at", "joinedAt", "date_joined",
        "join_date", "joined", "memberSince", "member_since",
    ),
    "last_seen": (
        "last_seen_at", "last_seen", "lastSeen", "last_active_at", "last_active", "lastActive",
        "last_online", "lastOnline", "last_status_at",
    ),
    "location": ("location", "city", "country"),
    "website": ("website", "website_url", "websiteUrl", "homepage", "blog", "external_url"),
    "followers": ("followers_count", "followersCount", "follower_count", "followerCount", "total_followers", "followers"),
    "following": ("following_count", "followingCount", "total_following", "following"),
    "posts": ("statuses_count", "posts_count", "postsCount", "post_count", "postCount", "editcount"),
}
_BIO_KEYS = ("bio", "bio_raw", "bio_excerpt", "description", "note", "about")
_AVATAR_KEYS = ("avatar_url", "avatar", "profile_image_url_https", "profile_image_url", "avatar_template")
# A forum draws a letter on a coloured disc for members without a picture. It
# is the same picture for everybody with that initial, so it identifies nobody.
_GENERATED_AVATAR = re.compile(r"letter_avatar|/letter/", re.IGNORECASE)

_MAX_LINKS = 20
_MAX_TEXT = 200_000
_DETAIL_WORDS = ("joined", "member since", "user since", "regist", "join date", "follower", "following")
_TAG = re.compile(r"<[^>]+>")
_SPACE = re.compile(r"\s+")


# --- values ---------------------------------------------------------------


def plain_text(value: Any, limit: int = 500) -> str:
    """``value`` as one line of text, without markup. "" unless it is a string."""
    if not isinstance(value, str):
        return ""
    if "<" in value:
        value = _TAG.sub(" ", value)
    return _SPACE.sub(" ", html.unescape(value)).strip()[:limit]


def web_address(value: Any) -> str:
    """``value`` as an http(s) address, or "". A bare ``example.org`` counts."""
    text = plain_text(value, 300)
    if not text or " " in text:
        return ""
    if "://" not in text:
        text = f"https://{text}"
    try:
        parts = urlsplit(text)
        host = parts.hostname or ""
    except ValueError:
        return ""
    if parts.scheme.lower() not in {"http", "https"} or parts.username or "." not in host.strip("."):
        return ""
    return text


def iso_date(value: Any) -> str:
    """The day named by an ISO date or a Unix time, as ``YYYY-MM-DD``; "" if neither."""
    moment = None
    if isinstance(value, str):
        value = value.strip()
        if re.fullmatch(r"\d{9,13}", value):
            value = int(value)
        elif re.match(r"\d{4}-\d{2}-\d{2}", value):
            try:
                moment = datetime.strptime(value[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
            except ValueError:
                return ""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        seconds = value / 1000 if value > 1e11 else value
        if not 6e8 < seconds < 1e11:
            return ""
        moment = datetime.fromtimestamp(seconds, tz=timezone.utc)
    return moment.strftime("%Y-%m-%d") if moment is not None and _plausible(moment) else ""


def _plausible(moment: datetime) -> bool:
    """Whether a site could have written this date: the web's time, and not the future."""
    return moment.year >= 1990 and moment <= datetime.now(timezone.utc) + timedelta(days=2)


def _count(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        return written_count(value)
    return int(value) if isinstance(value, (int, float)) and 0 <= value < 1e10 else None


def written_count(text: str) -> int | None:
    """``1,234``, ``1.234`` or ``12.5K`` as a number."""
    match = re.fullmatch(r"(\d{1,3}(?:[,.\u00a0\u202f]\d{3})+|\d+(?:[.,]\d{1,2})?)\s?([KkMmBb])?", text.strip())
    if not match:
        return None
    digits, unit = match.groups()
    if unit:
        return round(float(digits.replace(",", ".")) * {"k": 1e3, "m": 1e6, "b": 1e9}[unit.lower()]) \
            if digits.count(",") + digits.count(".") <= 1 else None
    if re.fullmatch(r"\d+[.,]\d{1,2}", digits):
        return None
    return int(re.sub(r"\D", "", digits))


def _host(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower().removeprefix("www.")
    except ValueError:
        return ""


def _same_site(url: str, page_url: str) -> bool:
    """Whether a link stays on the site it was found on, subdomains included."""
    a, b = _host(url), _host(page_url)
    return not a or a == b or a.endswith(f".{b}") or b.endswith(f".{a}")


class _Links:
    """Collects a page's links once each, leaving out those to the page's own site."""

    def __init__(self, page_url: str, own: bool) -> None:
        self.page_url, self.own = page_url, own
        self.items: list[dict[str, Any]] = []

    def add(self, value: Any, source: str) -> None:
        url = web_address(value)
        if (
            url and len(self.items) < _MAX_LINKS and not _same_site(url, self.page_url)
            and all(item["url"] != url for item in self.items)
        ):
            self.items.append({"url": url, "source": source, "own": self.own})


# --- a site's JSON answer -------------------------------------------------


def read_json_profile(records: list[dict], url: str) -> dict[str, Any]:
    """Profile fields from the JSON objects that describe one user, fullest first.

    An answer often names the user twice, once in full and once as a short entry
    in a list, so a field missing from one object is looked up in the next.
    """
    records = sorted(records, key=len, reverse=True)

    def values(keys):
        return (record[key] for record in records for key in keys if record.get(key) not in (None, "", [], {}))

    def text(keys, limit=500):
        return next(filter(None, (plain_text(value, limit) for value in values(keys))), "")

    details: dict[str, Any] = {}
    for field, keys in _JSON_KEYS.items():
        read = (
            iso_date if field in {"joined", "last_seen"} else _count if field in _COUNTS
            else web_address if field == "website" else lambda value: plain_text(value, 100)
        )
        found = next((v for v in map(read, values(keys)) if v not in (None, "")), None)
        if found is not None:
            details[field] = found
    if web_address(details.get("location", "")) and "://" in details["location"]:
        del details["location"]         # an address of the country's record, not its name

    links = _Links(url, own=True)
    links.add(details.get("website"), "website")
    for record in records:
        fields = record.get("fields")
        written = [record.get("note")] + [
            item.get("value") for item in (fields if isinstance(fields, list) else [])[:10] if isinstance(item, dict)
        ]
        for value in written:
            if isinstance(value, str) and "<a" in value:
                for node in LexborHTMLParser(value).css("a[rel~=me]"):
                    links.add(node.attributes.get("href"), "rel_me")

    avatar = next((
        value for value in values(_AVATAR_KEYS) if isinstance(value, str) and not _GENERATED_AVATAR.search(value)
    ), "")
    return {
        "name": text(("display_name", "displayName", "name"), 200), "bio": text(_BIO_KEYS),
        "avatar": urljoin(url, avatar.strip().replace("{size}", "240")) if avatar else "",
        "details": details, "links": links.items,
    }


# --- an HTML page ---------------------------------------------------------

_MONTHS = {
    name: number for number, names in enumerate((
        "jan january", "feb february", "mar march", "apr april", "may", "jun june", "jul july",
        "aug august", "sep sept september", "oct october", "nov november", "dec december",
    ), 1) for name in names.split()
}
_MONTH = "(?P<month>" + "|".join(sorted(_MONTHS, key=len, reverse=True)) + r")\.?"
_FULL_DATES = "|".join((
    r"(?P<iso>\d{4}-\d{2}-\d{2})",
    _MONTH + r"(?:\s+(?P<day>\d{1,2})(?:st|nd|rd|th)?,?)?,?\s+(?P<year>\d{4})",
    _MONTH.replace("month", "month2").join((r"(?P<day2>\d{1,2})(?:st|nd|rd|th)?\s+", r",?\s+(?P<year2>\d{4})")),
))
_WRITTEN_DATE = _FULL_DATES + r"|(?P<only>(?:19|20)\d{2})(?![/.-]?\d)"
_ANY_DATE = re.compile(rf"\b(?:{_FULL_DATES})\b", re.IGNORECASE)
_JOINED = re.compile(
    r"\b(?:joined|member since|registered|registration date|join date|user since)"
    r"(?:\s+(?:on|in|date))?\s*:?\s*(?:" + _WRITTEN_DATE + r")\b", re.IGNORECASE,
)
_NUMBER = r"\d[\d.,\u00a0\u202f]*(?:\s?[KkMmBb]\b)?"
_COUNT_TEXT = {
    "followers": re.compile(rf"(?P<before>{_NUMBER})?\s*\bfollowers?\b\s*:?\s*(?P<after>{_NUMBER})?", re.IGNORECASE),
    "following": re.compile(rf"(?P<before>{_NUMBER})?\s*\bfollowing\b\s*:?\s*(?P<after>{_NUMBER})?", re.IGNORECASE),
}


def _written_date(match: re.Match) -> str:
    """A date as precise as the page wrote it: ``2019``, ``2019-03`` or ``2019-03-12``."""
    parts = match.groupdict()
    if parts["iso"]:
        return iso_date(parts["iso"])
    year = parts["year"] or parts["year2"] or parts["only"]
    month = _MONTHS.get((parts["month"] or parts["month2"] or "").lower())
    day = parts["day"] or parts["day2"]
    try:
        moment = datetime(int(year), month or 1, int(day or 1), tzinfo=timezone.utc)
    except ValueError:
        return ""
    if not _plausible(moment):
        return ""
    return moment.strftime("%Y-%m-%d" if month and day else "%Y-%m" if month else "%Y")


def _only(values) -> Any:
    """The value when every reading agrees, otherwise None."""
    distinct = {value for value in values if value not in (None, "")}
    return distinct.pop() if len(distinct) == 1 else None


def _written_counts(text: str, pattern: re.Pattern) -> set[int]:
    found = set()
    # "Joined September 27, 2017 Following": the year is not a count.
    for match in pattern.finditer(_ANY_DATE.sub(" | ", text)):
        before, after = match["before"], match["after"]
        # "48 followers 120": either number could belong to the word.
        if (before is None) != (after is None):
            number = written_count((before or after).rstrip(".,\u00a0\u202f "))
            if number is not None:
                found.add(number)
    return found


def _ld_objects(tree: LexborHTMLParser):
    """Every JSON-LD object on the page."""
    for node in tree.css('script[type="application/ld+json"]')[:20]:
        try:
            pending = [json.loads(node.text() or "")]
        except (ValueError, RecursionError):
            continue
        visited = 0
        while pending and visited < 300:
            item = pending.pop()
            visited += 1
            if isinstance(item, list):
                pending.extend(item[:50])
            elif isinstance(item, dict):
                yield item
                pending.extend(value for value in item.values() if isinstance(value, (dict, list)))


def _is_type(item: dict, name: str) -> bool:
    kind = item.get("@type")
    return kind == name or isinstance(kind, list) and name in kind


def _page_person(objects: list[dict], username: str) -> tuple[dict, dict]:
    """The Person the page is about and its ProfilePage; ``{}`` for either not found.

    A page can describe other people too, such as an article's author, so a
    Person counts only as the subject of a ProfilePage or when it names the user.
    """
    for item in objects:
        if _is_type(item, "ProfilePage") and isinstance(item.get("mainEntity"), dict):
            return item["mainEntity"], item
    wanted = username.casefold()
    for item in objects:
        if _is_type(item, "Person"):
            named = [item.get(key) for key in ("alternateName", "identifier", "name", "url", "@id")]
            if any(
                isinstance(value, str)
                and wanted in (value.casefold().lstrip("@"), value.casefold().rstrip("/").rsplit("/", 1)[-1].lstrip("@"))
                for value in named
            ):
                return item, {}
    return {}, {}


def _place(value: Any) -> str:
    """A schema.org Place, PostalAddress or plain string as text."""
    if isinstance(value, dict):
        address = value.get("address")
        parts = [value.get("name")] if value.get("name") else [
            value.get(key) for key in ("addressLocality", "addressRegion", "addressCountry")
        ]
        found = ", ".join(filter(None, (plain_text(part, 60) for part in parts)))
        return found or (_place(address) if address is not value else "")
    return plain_text(value, 100)


def _visible_text(tree: LexborHTMLParser, source: str) -> str:
    """What a visitor reads, or "" when ``source`` has none of the words looked for.

    Removes scripts and styles from ``tree``, so it has to come last.
    """
    if tree.body is None or not any(word in source for word in _DETAIL_WORDS):
        return ""
    for tag in ("script", "style", "noscript", "template"):
        for node in tree.css(tag):
            node.decompose()
    return _SPACE.sub(" ", tree.body.text(separator=" "))[:_MAX_TEXT]


def read_html_profile(tree: LexborHTMLParser, url: str, username: str, source: str, description: str) -> dict[str, Any]:
    """``details`` and ``links`` of a profile page. ``source`` is its HTML in lower case.

    Takes ``tree`` apart; nothing may read the page from it afterwards.
    """
    details: dict[str, Any] = {}
    person, page = _page_person(list(_ld_objects(tree)), username)
    links = _Links(url, own=False)
    same_as = person.get("sameAs")
    for value in same_as if isinstance(same_as, list) else [same_as]:
        links.add(value, "json_ld")
    for node in tree.css("a[rel~=me], link[rel~=me]"):
        links.add(node.attributes.get("href"), "rel_me")

    text = _visible_text(tree, source)
    joined = iso_date(page.get("dateCreated")) or _only(map(_written_date, _JOINED.finditer(text)))
    place = _place(person.get("homeLocation")) or _place(person.get("address"))
    counts = {
        field: _only(_written_counts(description, pattern)) if _written_counts(description, pattern)
        else _only(_written_counts(text, pattern))
        for field, pattern in _COUNT_TEXT.items()
    }
    statistics = person.get("interactionStatistic") or page.get("interactionStatistic")
    for item in statistics if isinstance(statistics, list) else [statistics]:
        if isinstance(item, dict) and "FollowAction" in str(item.get("interactionType")):
            number = _count(item.get("userInteractionCount"))
            counts["followers"] = counts["followers"] if number is None else number
    for field, value in (("joined", joined), ("location", place), *counts.items()):
        if value not in (None, ""):
            details[field] = value
    return {"details": details, "links": links.items}


# --- what is the site's rather than the user's ----------------------------


def confirm_links(profile: dict[str, Any], control: dict[str, Any]) -> None:
    """Drop what a made-up user's page shows as well; what is left is the owner's.

    Works in place on a profile read from HTML.
    """
    shared = {link_key(item["url"]) for item in control.get("links", [])}
    profile["links"] = [
        {**item, "own": True} for item in profile.get("links", []) if link_key(item["url"]) not in shared
    ]
    known = control.get("details") or {}
    profile["details"] = {
        key: value for key, value in (profile.get("details") or {}).items() if known.get(key) != value
    }


def link_key(url: str) -> str:
    """An address without what varies between two links to one page."""
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return url
    query = f"?{parts.query}" if parts.query else ""
    return f"{_host(url)}{parts.path.rstrip('/')}{query}".casefold()


# --- showing them ---------------------------------------------------------


def details_line(profile: dict[str, Any], separator: str = " | ") -> str:
    """The details as one line of text, for a table cell."""
    details = profile.get("details") or {}
    labels = {"joined": "joined {}", "last_seen": "last seen {}", "followers": "{} followers",
              "following": "{} following", "posts": "{} posts"}
    parts = []
    for field in DETAIL_FIELDS:
        value = details.get(field)
        if value not in (None, ""):
            value = f"{value:,}" if type(value) is int else str(value)
            parts.append(labels.get(field, "{}").format(value))
    return separator.join(parts)


def details_brief(profile: dict[str, Any]) -> str:
    """The telling details, one short line each, for a narrow terminal column."""
    details = profile.get("details") or {}
    lines = []
    if details.get("joined"):
        lines.append(f"since {str(details['joined'])[:4]}")
    if details.get("location"):
        lines.append(str(details["location"])[:22])
    count = details.get("followers")
    if type(count) is int and count > 0:
        short = f"{count / 1e6:.1f}M" if count >= 1e6 else f"{count / 1e3:.0f}K" if count >= 1e4 else f"{count:,}"
        lines.append(f"{short} follower{'' if count == 1 else 's'}")
    return "\n".join(lines)
