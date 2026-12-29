from __future__ import annotations

import asyncio
import html
import json
import re
import secrets
import string
from dataclasses import replace
from urllib.parse import unquote, urljoin

from .compare import PageView, judge, read_control, shows_a_page
from .control import GONE_CODES, control_username, http_unavailable, page_shape, same_page
from .explain import build_explanation, detector_evidence
from .profile import confirm_links, read_json_profile
from .sites import SiteDefinition, SiteRequest, landing


def landed_at(response) -> str:
    """The address a request ended at, or was sent to when redirects are not followed."""
    target = response.final_url
    if 300 <= response.status < 400:
        location = next((v for k, v in response.headers.items() if k.lower() == "location"), "")
        if not location:
            return ""
        target = urljoin(target, location)
    return landing(target)


_QUOTE_RE = re.compile(r"""&(?:quot|apos|#0*3[49]|#x0*2[27]);|'""", re.IGNORECASE)


def _markers_in(markers, content: str) -> list[str]:
    """The markers found in a page, whichever quotes the page is written with.

    One site sends the same page as ``content='...'`` and as ``content="..."``
    from one request to the next. A marker that knows only one of them would let
    every second made-up name through.
    """
    found = [marker for marker in markers if marker in content]
    quoted = [marker for marker in markers if marker not in found and ('"' in marker or _QUOTE_RE.search(marker))]
    if quoted:
        page = _QUOTE_RE.sub('"', content)
        found += [marker for marker in quoted if _QUOTE_RE.sub('"', marker) in page]
    return found


def rule_evidence(site: SiteDefinition, response) -> dict:
    verdict, reason, strength = None, "no_rule_evidence", "none"
    presence = _markers_in(site.presence, response.content)
    absence = _markers_in(site.absence, response.content)
    if response.error or http_unavailable(response.status):
        reason = "http_unavailable"
    elif response.status in (404, 410):
        verdict, reason, strength = "Not Found", "http_gone", "explicit"
    elif any(marker in response.content for marker in site.error_markers):
        reason = "site_error"
    elif presence and absence:
        reason = "conflicting_markers"
    elif absence:
        verdict, reason, strength = "Not Found", "absence_marker", "explicit"
    elif site.missing_url and landed_at(response) == site.missing_url:
        if presence:
            reason = "conflicting_markers"
        else:
            verdict, reason, strength = "Not Found", "missing_url", "explicit"
    elif not 200 <= response.status < 300:
        reason = "http_unavailable"
    elif presence:
        verdict, reason, strength = "Found", "presence_marker", "explicit"
    elif site.check_type == "message" and site.absence and not site.presence:
        verdict, reason, strength = "Found", "absence_not_seen", "weak"
    elif site.check_type in {"status_code", "response_url"}:
        verdict = "Not Found" if response.status in site.error_codes else "Found"
        reason, strength = "status_rule", "weak"
    return {
        "verdict": verdict, "reason": reason, "strength": strength,
        "presence_matches": presence[:5], "absence_matches": absence[:5],
        "source": site.source, "engine": site.engine,
    }


# Keys that hold an account's handle and nothing else: a different value under
# one of them means the answer is about another account.
HANDLE_KEYS = ("login", "username", "acct", "screen_name", "handle", "uniqueId", "user_name", "userName")
# Keys that often hold the handle but may hold a display name instead: a match
# confirms the account, a mismatch says nothing.
LOOSE_HANDLE_KEYS = ("name", "slug")


def _handle(value: str) -> str:
    """A handle as sites compare them: no ``@``, case folded, ``_`` and space alike."""
    return value.strip().lstrip("@").replace("_", " ").casefold()


def _json_records(content: str):
    """Every object in a JSON answer, down to a bounded depth and count."""
    try:
        data = json.loads(content)
    except (ValueError, RecursionError):
        return
    pending, visited = [(data, 0)], 0
    while pending and visited < 200:
        item, depth = pending.pop()
        visited += 1
        if depth > 4:
            continue
        if isinstance(item, list):
            pending.extend((value, depth + 1) for value in item[:50])
        elif isinstance(item, dict):
            yield item
            pending.extend((value, depth + 1) for value in item.values() if isinstance(value, (dict, list)))


def json_names_another_user(content: str, *names: str) -> bool:
    """True when a JSON answer carries handles and none of them is one of ``names``.

    A search or lookup endpoint can answer with the closest account instead of
    the requested one; such an answer matches the site's presence marker while
    describing somebody else.
    """
    wanted, seen = set(map(_handle, names)), False
    for record in _json_records(content):
        for key in HANDLE_KEYS:
            value = record.get(key)
            if isinstance(value, str) and value.strip():
                if _handle(value) in wanted:
                    return False
                seen = True
    return seen


def json_profile(content: str, username: str, url: str, also: tuple[str, ...] = ()) -> dict | None:
    """The user ``username`` as a JSON answer describes them, or None if it names nobody so called.

    ``also`` holds other names the site has for the account (``SiteDefinition.account_names``).
    """
    wanted = {_handle(name) for name in (username, *also)}

    def named(record: dict, keys) -> bool:
        return any(isinstance(record.get(key), str) and _handle(record[key]) in wanted for key in keys)

    records = list(_json_records(content))
    # An object found by its handle is the user. One found by a name may be
    # anything so called (a badge, a group), so only the first of those counts.
    matches = (
        [record for record in records if named(record, HANDLE_KEYS)]
        or [record for record in records if named(record, LOOSE_HANDLE_KEYS)][:1]
    )
    if not matches:
        return None
    profile = read_json_profile(matches, url)
    return {
        **profile, "name_from_profile": bool(profile["name"]),
        "field_sources": {key: "site_api" if profile[key] else "missing" for key in ("name", "bio", "avatar")},
    }


def negative_username(site: SiteDefinition, username: str, rng=None) -> str | None:
    lengths = list(dict.fromkeys((16, len(username), 12, 8, 5, 3)))
    choose = rng.choice if rng is not None else secrets.choice
    alike = control_username(username, choose)
    if alike.casefold() != username.casefold() and site.accepts(alike):
        return alike
    for length in lengths:
        for alphabet in (string.ascii_lowercase + string.digits, string.ascii_lowercase, string.digits):
            candidate = "".join(choose(alphabet) for _ in range(length))
            if candidate.casefold() != username.casefold() and site.accepts(candidate):
                return candidate
    return None


def _control_is_wall(scanner, control, name: str, site: SiteDefinition) -> bool:
    """Whether the control answer is a challenge or error page rather than the site's own."""
    from .scanner import _looks_like_bot_wall

    try:
        bundle = scanner.extractor.extract(
            control.content, control.final_url, name, site.name, control.status,
            control.response_time, control.headers, control.redirect_count,
        )
    except Exception:  # noqa: BLE001 - an unreadable control verifies nothing
        return True
    return _looks_like_bot_wall(bundle.signals)


def _browser_enabled(scanner, site: SiteDefinition) -> bool:
    """Whether a page of ``site`` may be re-read in the browser when it is blocked.

    Only profile pages: an API probe answers JSON, which a browser would wrap
    in its own viewer, and a probe with custom headers would lose them.
    """
    return bool(
        scanner.config.use_playwright and scanner.browser_fallback is not None
        and not site.probe_url and not site.headers
    )


#: GitLab's sign-in page, and a page it shows visitors exactly when it shows
#: them profiles. A server closed to visitors sends both to the sign-in page.
_GITLAB_SIGN_IN = "/users/sign_in"
_GITLAB_PUBLIC_PAGE = "/explore"


async def _hides_everyone(scanner, site: SiteDefinition, session, rate_limiter) -> bool:
    """Whether a GitLab server now asks for a sign-in on every page.

    Its redirect then says nothing about the username. Asked once per server and
    scan. No answer leaves the redirect standing.
    """
    if not (site.missing_url or "").endswith(_GITLAB_SIGN_IN) or hasattr(scanner.fetch, "control_for"):
        return False        # a replayed corpus holds no such page
    known = scanner._closed_servers
    if site.missing_url not in known:
        url = urljoin(site.profile_url("a"), _GITLAB_PUBLIC_PAGE)
        page = await scanner.fetch(
            session, url, replace(scanner.config, request=SiteRequest(url)), rate_limiter, scanner.logger,
        )
        known[site.missing_url] = not page.error and landed_at(page) == site.missing_url
    return known[site.missing_url]


def _is_blank(response, username: str) -> bool:
    """Whether the page shows a visitor nothing: no title, no description, no text."""
    return not page_shape(response.content, response.final_url, username).tokens


def _still_names(response, username: str) -> bool:
    """Whether the address the site answered with still carries the username."""
    return username.casefold() in unquote(response.final_url).casefold()


_TITLE_RE = re.compile(r"<title[^>]*>([^<]*)", re.IGNORECASE)


def _title_names(response, username: str) -> bool:
    """Whether the page's title carries the username as a word of its own."""
    title = _TITLE_RE.search(response.content)
    return bool(title) and re.search(
        rf"(?<!\w){re.escape(username.casefold())}(?!\w)", html.unescape(title.group(1)).casefold(),
    ) is not None


def _only_names_this_user(response, username: str, control, name: str | None) -> bool:
    """Whether the title names this user, and a made-up user's title names nobody.

    A site that repeats whatever it was asked for names the made-up user too, and
    a word the site always has in its title is in both.
    """
    return bool(
        control is not None and not control.error and name
        and 200 <= response.status < 300 and 200 <= control.status < 300
        and not _challenge_page(control) and _TITLE_RE.search(control.content)
        and _title_names(response, username)
        and not _title_names(control, username) and not _title_names(control, name)
    )


def _challenge_page(response) -> bool:
    """A challenge or block page, judged from the status and the title alone."""
    from .impersonate import is_blocked, is_challenge

    if is_blocked(response) or is_challenge(response):
        return True
    title = response.content[:4096].lower()
    return any(marker in title for marker in (
        "<title>just a moment", "<title>attention required", "<title>access denied",
        "<title>checking your browser", "<title>making sure you", "<title>browser verification",
        "<title>validating browser", "cf-challenge", "challenge-platform",
    ))


async def _fetch(scanner, site: SiteDefinition, session, url, config, rate_limiter, observation):
    """The site's answer, re-read in the browser when the plain request was blocked.

    The rendered page replaces the blocked one only when it is not itself a
    block, so every check after this reads the best answer the site gave.
    """
    from .http import FetchResult

    response = await scanner.fetch(session, url, config, rate_limiter, scanner.logger)
    if not _browser_enabled(scanner, site) or not _challenge_page(response):
        return response
    if observation is not None:
        observation.update(outcome="attempted", source="rendered")
    started = asyncio.get_running_loop().time()
    try:
        code, content, final_url = await scanner.browser_fallback.fetch_page(url)
    except Exception as exc:  # noqa: BLE001 - the plain answer stands
        scanner.logger.debug("Browser re-check failed for %s: %s", site.name, exc)
        if observation is not None:
            observation["outcome"] = "unavailable"
        return response
    rendered = FetchResult(
        url=url, final_url=final_url, status=code or 200, content=content,
        response_time=asyncio.get_running_loop().time() - started, headers={"Content-Type": "text/html"},
        error=None, redirect_count=0, via="browser",
    )
    if _challenge_page(rendered):
        if observation is not None:
            observation["outcome"] = "still_blocked"
        return response
    if observation is not None:
        observation.update(outcome="selected", code=rendered.status)
    return rendered


#: Seconds before a site marked ``ask_twice`` is asked again.
SECOND_ASK_DELAY = 1.5


async def scan_defined_site(scanner, site: SiteDefinition, username, session, rate_limiter) -> dict:
    from .scanner import _looks_like_bot_wall

    profile_url = site.profile_url(username)
    request = site.request(username)
    source = getattr(scanner.sites_data, "sources", {}).get(site.source, {})
    analysis = {
        "site_definition": {
            "fingerprint": site.fingerprint, "source": site.source, "upstream_name": site.upstream_name,
            "source_sha256": source.get("sha256"), "revision": source.get("revision"),
            "tags": list(site.tags), "engine": site.engine, "live_verified": False,
        },
        "request": {"url": request.url, "identity": request.identity, "follow_redirects": request.follow_redirects},
    }
    checks = {
        "http": {"outcome": "not_run", "source": "http"},
        "bot_wall": {"outcome": "not_run", "source": "http"},
        "control": {"outcome": "not_run" if scanner.config.control_check else "disabled"},
        "browser": {"outcome": "not_run" if _browser_enabled(scanner, site) else "disabled", "source": "http"},
    }
    details, initial, reason = None, None, None
    response = None
    # A Found that rests on thin evidence is only kept when the site itself
    # says the control username does not exist; a merely different page is not enough.
    strict_control = False
    # The confidence of a Maybe that only core.compare can lift to Found.
    undecided = None
    status, confidence = "Skipped", 0
    if not site.accepts(username):
        reason = "invalid_site_username"
    else:
        config = replace(scanner.config, request=request)
        response = await _fetch(scanner, site, session, request.url, config, rate_limiter, checks["browser"])
        checks["http"].update(outcome="unavailable" if response.error else "received", code=response.status)
        if response.error:
            status = "Timeout" if response.status == 408 else "Error"
            analysis["error"], reason = response.error, "fetch_error"
        else:
            evidence = rule_evidence(site, response)
            if site.ask_twice and evidence["reason"] == "absence_marker":
                await asyncio.sleep(SECOND_ASK_DELAY)
                again = await _fetch(scanner, site, session, request.url, config, rate_limiter, checks["browser"])
                if not again.error:
                    response, evidence = again, rule_evidence(site, again)
                    checks["http"]["code"] = response.status
            analysis["rule"] = evidence
            checks["site_rule"] = {"outcome": evidence["reason"], "source": site.source}
            content_type = next((v for k, v in response.headers.items() if k.lower() == "content-type"), "")
            is_json = "json" in content_type.lower() or response.content.lstrip().startswith(("{", "["))
            analysis["model_applicable"] = not is_json
            signals, features = {}, {}
            if is_json:
                names = site.account_names(username)
                profile = json_profile(response.content, username, profile_url, names)
                signals["profile"] = profile or {}
                status, confidence = "Maybe", 50
                if evidence["verdict"] == "Found" and (profile or not json_names_another_user(response.content, *names)):
                    # The answer names the username, or the site's own marker for
                    # an existing account matched: either is the site saying yes.
                    # A bare status code is thinner, and needs the control's "no".
                    if profile or evidence["strength"] == "explicit":
                        status, confidence = "Found", 75
                    elif scanner.config.control_check:
                        status, confidence, strict_control = "Found", 65, True
                analysis.update(method="site-rule-json", probability=None, features={}, signals=signals)
                if status != "Found" and not profile:
                    reason = "username_not_confirmed"
            else:
                bundle = scanner.extractor.extract(
                    response.content, response.final_url, username, site.name, response.status,
                    response.response_time, response.headers, response.redirect_count,
                )
                signals, features = bundle.signals, bundle.features
                detection = scanner.detector.predict(features)
                details = initial = detector_evidence(detection)
                status, confidence = detection.status, detection.confidence
                analysis.update(
                    method=f"{detection.method}+site-rule", probability=detection.probability,
                    score=detection.score, features=features, signals=signals,
                )
                if evidence["verdict"] == "Found" and evidence["strength"] == "explicit":
                    if status == "Not Found":
                        status, confidence, reason = "Maybe", 50, "rule_model_conflict"
                    else:
                        status, confidence = "Found", max(confidence, 75)
            blocked = _looks_like_bot_wall(signals)
            # Where no rule decided, the comparison model may: on sites without
            # one, and on those whose markers no longer match anything.
            compares = (
                evidence["verdict"] is None and evidence["reason"] == "no_rule_evidence" and not is_json
                and scanner.config.control_check and scanner.detector.compare_model is not None
                and shows_a_page(response.status, blocked)
            )
            checks["bot_wall"]["outcome"] = "detected" if blocked else "clear"
            if blocked:
                status, confidence, reason = "Maybe", 50, "bot_wall"
            elif evidence["reason"] == "missing_url" and await _hides_everyone(scanner, site, session, rate_limiter):
                status, confidence, reason = "Maybe", 50, "sign_in_required"
            elif evidence["verdict"] == "Not Found":
                status, confidence = "Not Found", 90
                reason = "http_gone" if response.status in (404, 410) else "rule_absence"
            elif evidence["verdict"] is None and site.check_type is not None:
                if (
                    status == "Found" and not is_json and evidence["reason"] == "no_rule_evidence"
                    and scanner.config.control_check and not _is_blank(response, username)
                ):
                    # The rule's markers matched nothing (sites change their
                    # markup), but the page itself reads as a profile.
                    confidence, strict_control = min(confidence, 65), True
                    analysis["method"] = f"{analysis['method']}-stale-rule"
                elif status == "Maybe" and compares and _still_names(response, username):
                    # Less convincing on its own, so the page also has to differ
                    # from the refusal the way an account's page does.
                    undecided, strict_control, status = 50, True, "Found"
                else:
                    status, confidence, reason = "Maybe", 50, evidence["reason"]
            elif status == "Not Found" and http_unavailable(response.status):
                status, confidence, reason = "Maybe", min(confidence, 50), "http_unavailable"
            elif (
                status == "Maybe" and not is_json and scanner.config.control_check
                and evidence["verdict"] == "Found" and _still_names(response, username)
            ):
                # The page alone is not convincing, but the site answered this
                # address with success. Whether that means anything is up to the
                # control: it does if a made-up name is refused.
                status, confidence, strict_control = "Found", 65, True
                analysis["method"] = f"{analysis['method']}-status"

            if status == "Maybe" and reason is None and compares:
                undecided, status = confidence, "Found"

            if status == "Found" and scanner.config.control_check:
                key = site.fingerprint
                cached = key in scanner._defined_controls
                if not cached:
                    name = negative_username(site, username)
                    recorded = getattr(scanner.fetch, "control_for", None)
                    if recorded is not None:
                        # A corpus knows a renamed site by the name it had then.
                        # An entry merged from two has a recording of each address.
                        known = list(filter(None, map(recorded, (site.name, *site.aliases))))
                        candidate = next((c for c in known if site.accepts(c[0]) and site.request(c[0]).url == c[1]), known[0] if known else None)
                        name = candidate[0] if candidate and site.accepts(candidate[0]) else None
                    control = None
                    if name:
                        control_request = site.request(name)
                        control = await _fetch(
                            scanner, site, session, control_request.url,
                            replace(scanner.config, request=control_request), rate_limiter, None,
                        )
                    scanner._defined_controls[key] = (name, control)
                name, control = scanner._defined_controls[key]
                outcome, comparison = "unavailable", None
                if control is not None:
                    control_evidence = rule_evidence(site, control)

                    def compared() -> str:
                        equal = same_page(
                            page_shape(response.content, response.final_url, username),
                            page_shape(control.content, control.final_url, name),
                        )
                        return "same" if equal else "different"

                    if control_evidence["verdict"] == "Not Found":
                        # 404 for a made-up name and success for this one is the
                        # site's own answer, even when the text is the same: a
                        # wiki shows both an account without a user page and an
                        # unknown name the same "no such page" text.
                        refused = control.status in GONE_CODES and 200 <= response.status < 300
                        # So is its "no such user" text on one page and not on the
                        # other, however alike the rest of the two pages is.
                        told = control_evidence["reason"] == "absence_marker" and evidence["verdict"] == "Found"
                        outcome = "different" if refused or told else compared()
                    elif control_evidence["verdict"] == "Found":
                        outcome = "same"
                    elif (
                        not strict_control
                        and control_evidence["reason"] in {"no_rule_evidence", "conflicting_markers"}
                        and (site.check_type is None or (evidence["verdict"] == "Found" and evidence["strength"] == "explicit"))
                        and not _control_is_wall(scanner, control, name, site)
                    ):
                        # The site answered the control with an ordinary page that
                        # carries none of its markers (a sign-in or search page).
                        # With an explicit marker on the real page, or no rule at
                        # all, the two pages are told apart by what they show.
                        outcome = compared()
                checks["control"].update(outcome=outcome, cached=cached, source="http")
                profile = signals.get("profile") or {}
                control_page = None
                if outcome == "different" and (compares or not is_json and (profile.get("links") or profile.get("details"))):
                    control_page = read_control(scanner.extractor, scanner.detector, control, name, site.name)
                    if not is_json:
                        confirm_links(profile, control_page.profile)
                if control_page is not None and compares:
                    comparison = judge(
                        scanner.detector.compare_model,
                        PageView(features, page_shape(response.content, response.final_url, username)), control_page,
                    )
                    if comparison.probability is not None:
                        checks["control"]["probability"] = round(comparison.probability, 4)
                if undecided is not None:
                    if comparison is not None and comparison.confirms:
                        confidence, reason = 65, "account_by_comparison"
                        analysis["method"] = f"{analysis['method']}-comparison"
                    else:
                        status, confidence = "Maybe", undecided
                        reason = "same_as_control" if outcome == "same" else evidence["reason"] if site.check_type else None
                elif site.check_type is None and comparison is not None and comparison.doubts:
                    status, confidence, reason = "Maybe", min(confidence, 55), "unlike_an_account"
                elif (
                    outcome != "different" and evidence["verdict"] == "Found" and not is_json
                    and _only_names_this_user(response, username, control, name)
                ):
                    confidence, reason = min(confidence, 65), "only_this_user"
                elif outcome == "unavailable" and site.conclusive and evidence["reason"] == "presence_marker":
                    pass        # the marker settles it; the site just won't answer for a made-up name
                elif outcome != "different":
                    status, confidence = "Maybe", min(confidence, 55)
                    reason = "same_as_control" if outcome == "same" else "control_unavailable"

    analysis["explanation"] = build_explanation(
        status, confidence, code=response.status if response else 0,
        detector=details, initial=initial, checks=checks, features=analysis.get("features"), reason=reason,
    )
    if site.undecided and status == "Maybe":
        analysis["explanation"]["final"]["undecided"] = True
    return {
        "site": site.name, "url": profile_url,
        "final_url": profile_url if site.probe_url else (response.final_url if response else profile_url),
        "status": status, "code": response.status if response else 0,
        "response_time": round(response.response_time, 2) if response else 0.0,
        "confidence": confidence, "ai_analysis": analysis,
    }
