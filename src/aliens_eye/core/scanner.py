import asyncio
import json
import time
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Any
from urllib.parse import quote

import aiohttp

from aliens_eye.utils.console import ScanView, get_console, render_explanations

from .analyzer import FeatureExtractor
from .browser import BrowserFallback
from .compare import Comparison, ControlPage, PageView, judge, read_control, shows_a_page
from .config import DEFAULT_HEADERS, MAX_HEADER_SIZE, ScannerConfig
from .control import control_username, http_overrule, http_unavailable, page_shape
from .detector import Detector
from .explain import build_explanation, detector_evidence
from .fingerprints import FingerprintStore, build_fingerprint
from .http import KEEPALIVE_SECONDS, describe_error, fetch_url
from .profile import confirm_links
from .rate_limit import DomainRateLimiter
from .sites import SiteCatalog, catalog_from_dict, read_json
from .variations import generate_username_variations, scan_cost


@dataclass
class ScanResult:
    site: str
    url: str
    final_url: str
    status: str
    code: int
    response_time: float
    confidence: int
    ai_analysis: dict[str, Any]


def load_sites_data(path: Path | None = None, *, catalog: str = "standard") -> dict[str, str]:
    """Load site definitions from a custom path or the packaged sites.json."""
    if path is not None:
        data = read_json(Path(path))
    else:
        if catalog not in {"standard", "extended"}:
            raise ValueError("catalog must be 'standard' or 'extended'")
        resource = "extended_sites.json" if catalog == "extended" else "sites.json"
        text = (resources.files("aliens_eye.data") / resource).read_text("utf-8")
        data = json.loads(text)
    if isinstance(data, dict) and "schema_version" in data:
        result = catalog_from_dict(data)
        if path is None and catalog == "extended":
            from aliens_eye.catalog import merge_catalogs

            community = json.loads((resources.files("aliens_eye.data") / "community_sites.json").read_text("utf-8"))
            result = merge_catalogs(result, catalog_from_dict(community))
        return result
    if not isinstance(data, dict) or any(not isinstance(v, str) for v in data.values()):
        raise ValueError("Sites must be a URL map or a versioned site catalog")
    return data


def load_site_plugins(extra_dirs: list[Path] | None = None) -> dict[str, str]:
    """Merge every ``*.json`` site map found in the plugin directories.

    Looks in ``./sites.d/`` and the user config dir's ``sites.d/`` by default,
    plus any ``extra_dirs``. Each file must be a ``{site_name: url_template}``
    map; later files override earlier ones on name conflicts.
    """
    from platformdirs import user_config_dir

    dirs = [Path("sites.d"), Path(user_config_dir("aliens_eye")) / "sites.d"]
    dirs.extend(extra_dirs or [])
    merged: dict[str, str] = {}
    for directory in dirs:
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("*.json")):
            try:
                data = load_sites_data(path)
            except (OSError, ValueError):
                continue
            if isinstance(data, dict):
                merged = merge_site_maps(merged, data)
    return merged


def merge_site_maps(base: dict[str, str], extra: dict[str, str]) -> dict[str, str]:
    from .sites import CatalogError, SiteDefinition

    if not isinstance(base, SiteCatalog) and not isinstance(extra, SiteCatalog):
        return {**base, **extra}
    definitions = dict(base.definitions) if isinstance(base, SiteCatalog) else {}
    sources = dict(base.sources) if isinstance(base, SiteCatalog) else {}
    issues = list(getattr(base, "issues", [])) + list(getattr(extra, "issues", []))
    for name, url in base.items():
        if name not in definitions:
            try:
                definitions[name] = SiteDefinition.from_dict(name, {"url": url})
            except CatalogError as exc:
                issues.append({"source": "legacy", "site": name, "reason": str(exc)})
                continue
    extra_items = ((name, site.url) for name, site in extra.definitions.items()) if isinstance(extra, SiteCatalog) else extra.items()
    for name, url in extra_items:
        if isinstance(extra, SiteCatalog):
            definitions[name] = extra.definitions[name]
        else:
            definitions[name] = SiteDefinition.from_dict(name, {"url": url})
    if isinstance(extra, SiteCatalog):
        sources.update(extra.sources)
    return SiteCatalog(
        definitions, sources,
        issues,
        getattr(base, "deduplicated", 0) + getattr(extra, "deduplicated", 0),
    )


def load_nsfw_sites() -> list[str]:
    """Names of sites flagged as NSFW, shipped as package data."""
    try:
        text = (resources.files("aliens_eye.data") / "nsfw_sites.json").read_text("utf-8")
        return json.loads(text)
    except (FileNotFoundError, json.JSONDecodeError):
        return []


def filter_sites(
    sites: dict[str, str],
    include: list[str] | None = None,
    exclude: list[str] | None = None,
    *,
    tags: list[str] | None = None,
    sources: list[str] | None = None,
    exclude_nsfw: bool = False,
) -> dict[str, str]:
    """Filter sites by case-insensitive substring match on the site name."""
    result = sites
    def names_for(name):
        definition = getattr(sites, "definitions", {}).get(name)
        return (name, *definition.aliases) if definition else (name,)

    if include:
        terms = [t.lower() for t in include if t]
        result = {
            name: tmpl
            for name, tmpl in result.items()
            if any(term in alias.lower() for term in terms for alias in names_for(name))
        }
    if exclude:
        terms = [t.lower() for t in exclude if t]
        result = {
            name: tmpl
            for name, tmpl in result.items()
            if not any(term in alias.lower() for term in terms for alias in names_for(name))
        }
    if isinstance(sites, SiteCatalog):
        wanted_tags = {t.casefold() for t in tags or []}
        wanted_sources = {s.casefold() for s in sources or []}
        result = {
            name: url for name, url in result.items()
            if (not exclude_nsfw or not sites.definitions[name].nsfw)
            and (not wanted_tags or wanted_tags.intersection(t.casefold() for t in sites.definitions[name].tags))
            and (not wanted_sources or wanted_sources.intersection(
                (sites.definitions[name].source, *sites.definitions[name].also_in)
            ))
        }
        return sites.subset(result)
    if tags or sources:
        return {}
    return result


def format_site_url(site_name: str, url_template: str, username: str) -> str:
    """Substitute a username into a site's URL template, percent-encoded.

    ``quote()`` leaves ASCII letters/digits/``-_.~`` untouched, so ordinary
    handles are unaffected; non-ASCII (CJK, etc.) and otherwise URL-unsafe
    characters (spaces, ``@``, ``#``, ...) are percent-encoded rather than
    pasted into the URL verbatim.
    """
    encoded = quote(username, safe="")
    try:
        url = url_template.format(encoded)
    except (KeyError, IndexError):
        url = url_template.replace("{}", encoded)
        if "{" in url:
            url = f"https://{site_name}.com/{encoded}"
    except Exception:
        url = f"https://{site_name}.com/{encoded}"
    return url


# Phrases that show up in the title or meta tags of anti-bot, verification and
# error pages: Cloudflare interstitials, CAPTCHAs, access-denied and outage
# pages. A match means the response is that kind of page, not a user profile.
_BOT_WALL_KEYWORDS = (
    "just a moment",
    "checking your browser",
    "client challenge",
    "captcha",
    "verify you are human",
    "verify your browser",
    "security verification",
    "access denied",
    "attention required",
    "please wait",
    "too many requests",
    "ddos",
    "general error",
    "internal server error",
    "temporarily unavailable",
    "has been retired",
    "are you human",
    "you're not a bot",
    "browser verification",
    "validating browser",
    "the request could not be",
    "invalid user",
)


def _looks_like_bot_wall(signals: dict[str, Any]) -> bool:
    """Whether a response is an anti-bot, verification or error page, not a profile."""
    title = str(signals.get("title", "") or "").lower()
    meta = " ".join(str(m) for m in (signals.get("meta_samples") or [])).lower()
    haystack = f"{title} {meta}"
    return any(keyword in haystack for keyword in _BOT_WALL_KEYWORDS)


def build_connector(
    config: ScannerConfig, limit: int, resolver=None
) -> aiohttp.BaseConnector:
    """TCP connector, or a SOCKS proxy connector when a socks:// proxy is set.

    ``resolver`` is for fetches of URLs taken from scanned pages; see
    ``core.netguard.PublicOnlyResolver``. It has no effect through a SOCKS
    proxy, where the proxy does the resolving.

    ``keepalive_timeout`` is kept short on purpose; see ``KEEPALIVE_SECONDS``.
    """
    if config.proxy and config.proxy.lower().startswith(("socks4://", "socks5://")):
        from aiohttp_socks import ProxyConnector

        return ProxyConnector.from_url(
            config.proxy, limit=limit, keepalive_timeout=KEEPALIVE_SECONDS
        )
    if resolver is not None:
        return aiohttp.TCPConnector(
            limit=limit, resolver=resolver, keepalive_timeout=KEEPALIVE_SECONDS
        )
    return aiohttp.TCPConnector(limit=limit, keepalive_timeout=KEEPALIVE_SECONDS)


def build_session(
    config: ScannerConfig,
    limit: int,
    headers: dict[str, str] | None = None,
    resolver=None,
) -> aiohttp.ClientSession:
    """Session for fetching site pages, with the header-size limit raised.

    aiohttp caps a single header line at 8190 bytes, which some real sites
    exceed; the request then fails outright instead of returning the page. Every
    path that fetches profile pages should build its session here so the limit,
    the headers and the proxy connector stay consistent.
    """
    return aiohttp.ClientSession(
        headers=DEFAULT_HEADERS if headers is None else headers,
        connector=build_connector(config, limit, resolver),
        max_line_size=MAX_HEADER_SIZE,
        max_field_size=MAX_HEADER_SIZE,
    )


async def overrule_found(status_code: int, signals: dict[str, Any], compare=None):
    """Whether a page scored Found should be reported as something else.

    Returns ``(status, reason)`` or None. The checks run cheapest first, and
    ``compare`` (an async callable giving a ``Comparison`` or None, or None to
    skip it) is only awaited when nothing else has settled the matter, since it
    costs a request.
    Shared by the scanner and the self-check so that both report the same thing.
    """
    overruled = http_overrule(status_code)
    if overruled is None and _looks_like_bot_wall(signals):
        overruled = ("Maybe", "botwall-capped")
    if overruled is None and compare is not None and (comparison := await compare()) is not None:
        if comparison.same:
            overruled = ("Maybe", "same-as-missing-user")
        elif comparison.doubts:
            overruled = ("Maybe", "unlike-an-account")
    return overruled


async def confirm_maybe(status_code: int, signals: dict[str, Any], compare) -> bool:
    """Whether a page scored Maybe is an account after all, going by the site's page for nobody.

    Costs a request, so only a page that could be a profile is asked about.
    Shared by the scanner and the self-check, like ``overrule_found``.
    """
    if not shows_a_page(status_code, _looks_like_bot_wall(signals)):
        return False
    comparison = await compare()
    return comparison is not None and comparison.confirms


class UsernameScanner:
    """Coordinates async scanning across all platforms."""

    def __init__(
        self,
        sites_data: dict[str, str],
        config: ScannerConfig,
        extractor: FeatureExtractor,
        detector: Detector,
        fingerprints: FingerprintStore,
        logger,
        browser_fallback: BrowserFallback | None = None,
        checkpoint=None,
        fetch=fetch_url,
        on_result=None,
        console=None,
    ) -> None:
        # ``fetch`` is the single seam between the scanner and the network.
        # Swapping it for aliens_eye.corpus.replay.ReplayFetcher runs the whole
        # pipeline off a frozen corpus with every downstream stage unchanged.
        self.fetch = fetch
        # Optional ``on_result(username, result)`` progress hook, called once per
        # site as it completes. May be sync or async. Used by callers that are not
        # a terminal -- a web UI streaming progress, for instance.
        self.on_result = on_result
        self.sites_data = sites_data
        self.config = config
        self.extractor = extractor
        self.detector = detector
        self.fingerprints = fingerprints
        self.logger = logger
        self.browser_fallback = browser_fallback
        self.checkpoint = checkpoint
        # Injectable, like ScanView's, so a library caller can silence one scan
        # without touching the process-wide console.
        self.console = console or get_console()

        # What each site shows for a username that does not exist, fetched the
        # first time a page has to be compared. None: it could not be fetched.
        self._controls: dict[str, ControlPage | None] = {}
        self._defined_controls: dict[str, tuple] = {}
        # Servers asked whether they show profiles to visitors at all.
        self._closed_servers: dict[str, bool] = {}

        # One warning per scan for a browser fallback that will not start.
        # Hundreds of Maybes each fail the same way, and at debug level the
        # whole scan looked healthy while none of them were re-checked (#26).
        self._fallback_warned = False

        self.results_dir = config.output_dir
        self.results_dir.mkdir(parents=True, exist_ok=True)

    def reset_cycle(self) -> None:
        self._controls.clear()
        self._defined_controls.clear()
        self._closed_servers.clear()
        self._fallback_warned = False

    async def scan_with_variations(
        self, base_username: str, level: str
    ) -> dict[str, list[dict[str, Any]]]:
        variations = generate_username_variations(base_username, level)
        all_results: dict[str, list[dict[str, Any]]] = {}

        self.console.print(
            f"\n[blue]Scan level:[/blue] [bold yellow]{level.upper()}[/bold yellow]"
            f"  [blue]|[/blue]  [blue]{len(variations)} username variation(s)[/blue]"
        )
        if len(variations) > 1:
            preview = ", ".join(variations[:5])
            more = f" and {len(variations) - 5} more..." if len(variations) > 5 else ""
            self.console.print(f"[dim]Variations: {preview}{more}[/dim]")
            cost = scan_cost(len(variations), len(self.sites_data))
            self.console.print(f"[dim]This will make {cost.describe()}.[/dim]")

        if not base_username.isascii():
            self.console.print(
                "[dim]Note: non-ASCII username. URLs are percent-encoded, but many "
                "platforms key profiles by an internal ID rather than the display "
                "handle, so results on those sites may be unreliable.[/dim]"
            )

        for username in variations:
            results = await self.scan_all_sites(username)
            all_results[username] = results

        return all_results

    async def scan_all_sites(self, username: str) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        if not self.sites_data:
            return results

        done: dict[str, dict[str, Any]] = (
            self.checkpoint.results_for(username) if self.checkpoint else {}
        )
        if isinstance(self.sites_data, SiteCatalog):
            done = {
                name: result for name, result in done.items()
                if name in self.sites_data
                and (result.get("ai_analysis") or {}).get("site_definition", {}).get("fingerprint")
                == self.sites_data.definitions[name].fingerprint
            }
        pending = {site: tmpl for site, tmpl in self.sites_data.items() if site not in done}
        results.extend(done.values())
        if done:
            self.console.print(
                f"[dim]Resuming {username}: {len(done)} site(s) from checkpoint, "
                f"{len(pending)} remaining.[/dim]"
            )
        if not pending:
            if self.config.explain:
                render_explanations(self.console, results)
            return results

        conn_limit = max(1, min(self.config.concurrent, len(pending)))
        rate_limiter = DomainRateLimiter()
        queue: asyncio.Queue[tuple[str, str]] = asyncio.Queue()
        for site, tmpl in pending.items():
            queue.put_nowait((site, tmpl))

        view = ScanView(self.console)
        view.start(username, len(pending))

        start_time = time.monotonic()
        try:
            resolver = None
            if isinstance(self.sites_data, SiteCatalog) and not self.config.proxy:
                from .netguard import PublicOnlyResolver

                resolver = PublicOnlyResolver()
            async with build_session(self.config, conn_limit, resolver=resolver) as session:
                workers = [
                    asyncio.create_task(
                        self._worker(queue, username, session, rate_limiter, results, view)
                    )
                    for _ in range(conn_limit)
                ]
                try:
                    await queue.join()
                finally:
                    # Also when the scan itself is cancelled (a caller's timeout):
                    # otherwise the workers outlive it, blocked on requests and a
                    # queue that nothing will ever drain.
                    for worker in workers:
                        worker.cancel()
                    await asyncio.gather(*workers, return_exceptions=True)
        finally:
            view.stop()

        total_time = time.monotonic() - start_time
        view.render_results(results, self.config.show_maybe)
        if self.config.explain:
            render_explanations(self.console, results)
        view.render_summary(results, total_time)
        return results

    async def _worker(
        self,
        queue: asyncio.Queue[tuple[str, str]],
        username: str,
        session: aiohttp.ClientSession,
        rate_limiter: DomainRateLimiter,
        results: list[dict[str, Any]],
        view: ScanView,
    ) -> None:
        while True:
            try:
                site, tmpl = await queue.get()
            except asyncio.CancelledError:
                break
            try:
                result = await asyncio.wait_for(
                    self._scan_site(site, tmpl, username, session, rate_limiter),
                    self._site_deadline(),
                )
                results.append(result)
            except asyncio.TimeoutError:
                url = self._format_url(site, tmpl, username)
                self.logger.debug("Gave up on %s after %.0fs", site, self._site_deadline())
                result = {
                    "site": site,
                    "url": url,
                    "final_url": url,
                    "status": "Timeout",
                    "code": 408,
                    "response_time": 0.0,
                    "confidence": 0,
                    "ai_analysis": {
                        "error": "no answer within the per-site deadline",
                        "explanation": build_explanation("Timeout", 0, code=408, reason="site_deadline"),
                    },
                }
                results.append(result)
            except Exception as exc:
                url = self._format_url(site, tmpl, username)
                self.logger.debug("Worker failed for %s: %s", site, exc)
                result = {
                    "site": site,
                    "url": url,
                    "final_url": url,
                    "status": "Error",
                    "code": 0,
                    "response_time": 0.0,
                    "confidence": 0,
                    "ai_analysis": {
                        "error": str(exc),
                        "explanation": build_explanation("Error", 0, reason="worker_error"),
                    },
                }
                results.append(result)
            if self.checkpoint is not None:
                try:
                    await self.checkpoint.record(username, site, result)
                except Exception as exc:  # noqa: BLE001 - checkpoint is best-effort
                    self.logger.debug("Checkpoint write failed for %s: %s", site, exc)
            if self.on_result is not None:
                try:
                    outcome = self.on_result(username, result)
                    if asyncio.iscoroutine(outcome):
                        await outcome
                except Exception as exc:  # noqa: BLE001 - a progress hook must never kill a scan
                    self.logger.debug("on_result hook failed for %s: %s", site, exc)
            view.advance(result["status"])
            queue.task_done()

    def _site_deadline(self) -> float:
        """Longest one site's check may take, whatever goes wrong inside it.

        Every attempt has its own timeout and every wait between attempts is
        capped, so a healthy check ends well inside this. It exists for the
        cases those bounds miss: a scan is only as fast as its slowest site, and
        one that never returns holds the whole scan open.
        """
        config = self.config
        budget = (config.retries + 1) * (config.timeout + config.backoff_cap + config.jitter)
        if config.control_check:
            budget *= 2     # a Found or Maybe can be followed by one more request to the same site
        if config.use_playwright and self.browser_fallback is not None:
            budget += 60.0
        return budget * 1.5 + 1.0

    async def _compare_with_missing_user(
        self,
        site_name: str,
        url_template: str,
        username: str,
        fetch,
        session: aiohttp.ClientSession,
        rate_limiter: DomainRateLimiter,
        observation: dict[str, Any] | None = None,
        features: dict[str, float] | None = None,
    ) -> Comparison | None:
        """This page against the one the site shows for a user who doesn't exist.

        Sites that answer every profile address with the same page (a JavaScript
        shell, a soft "not found", a redirect to search) cannot be read for
        existence from that page. See ``core.control``. When the pages differ
        and ``features`` describes this one, ``core.compare`` scores how. None
        when there is nothing to compare with.
        """
        cached = site_name in self._controls
        if not cached:
            control_page = None
            # A replayed corpus cannot be asked for a new username; it offers one
            # it recorded instead.
            recorded = getattr(self.fetch, "control_for", None)
            name, url = control_username(username), None
            if recorded is not None:
                name, url = recorded(site_name) or (name, None)
            url = url or self._format_url(site_name, url_template, name)
            try:
                control = await self.fetch(session, url, self.config, rate_limiter, self.logger)
                if not control.error:
                    control_page = read_control(self.extractor, self.detector, control, name, site_name)
            except Exception as exc:  # noqa: BLE001 - no control means no second opinion, not a failed scan
                self.logger.debug("Control fetch failed for %s: %s", site_name, exc)
            self._controls[site_name] = control_page
        control_page = self._controls[site_name]
        if control_page is None:
            if observation is not None:
                observation.update(outcome="unavailable", cached=cached, source="http")
            return None
        comparison = judge(
            self.detector.compare_model if features is not None else None,
            PageView(features or {}, page_shape(fetch.content, fetch.final_url, username)), control_page,
        )
        if observation is not None:
            observation.update(outcome="same" if comparison.same else "different", cached=cached, source="http")
            if comparison.probability is not None:
                observation["probability"] = round(comparison.probability, 4)
        return comparison

    async def _scan_site(
        self,
        site_name: str,
        url_template: str,
        username: str,
        session: aiohttp.ClientSession,
        rate_limiter: DomainRateLimiter,
    ) -> dict[str, Any]:
        definition = getattr(self.sites_data, "definitions", {}).get(site_name)
        if definition is not None:
            from .site_rules import scan_defined_site

            return await scan_defined_site(self, definition, username, session, rate_limiter)
        url = self._format_url(site_name, url_template, username)
        fetch = await self.fetch(session, url, self.config, rate_limiter, self.logger)

        if fetch.error and fetch.status == 408:
            status_text = "Timeout"
        elif fetch.error:
            status_text = "Error"
        else:
            status_text = "Unknown"

        ai_analysis: dict[str, Any] = {}
        confidence = 0
        details = initial = None
        reason = "fetch_error" if fetch.error else None
        checks = {
            "http": {"outcome": "unavailable" if fetch.error else "received", "code": fetch.status, "source": "http"},
            "bot_wall": {"outcome": "not_run", "source": "http"},
            "control": {"outcome": "not_run" if self.config.control_check else "disabled"},
            "browser": {"outcome": "not_run" if self.config.use_playwright else "disabled"},
        }
        if not fetch.error:
            try:
                bundle = self.extractor.extract(
                    fetch.content,
                    fetch.final_url,
                    username,
                    site_name,
                    fetch.status,
                    fetch.response_time,
                    fetch.headers,
                    fetch.redirect_count,
                )
            except Exception as exc:
                self.logger.debug("Feature extraction failed for %s: %s", site_name, exc)
                return {
                    "site": site_name,
                    "url": url,
                    "final_url": fetch.final_url or url,
                    "status": "Error",
                    "code": 0,
                    "response_time": round(fetch.response_time, 2),
                    "confidence": 0,
                    "ai_analysis": {
                        "error": str(exc),
                        "explanation": build_explanation(
                            "Error", 0, checks=checks, reason="extraction_error",
                        ),
                    },
                }

            fingerprint = build_fingerprint(bundle.fingerprint)
            fingerprint_score = self.fingerprints.score(site_name, fingerprint)
            bundle.features["fingerprint_match_found"] = float(
                fingerprint_score["match_found"]
            )
            bundle.features["fingerprint_match_not_found"] = float(
                fingerprint_score["match_not_found"]
            )

            detection = self.detector.predict(bundle.features)
            initial = details = detector_evidence(detection)
            checks["bot_wall"]["outcome"] = "detected" if _looks_like_bot_wall(bundle.signals) else "clear"
            status_text = detection.status
            confidence = detection.confidence

            ai_analysis = {
                "method": detection.method,
                "score": detection.score,
                "probability": detection.probability,
                "features": bundle.features,
                "signals": bundle.signals,
            }

            if (
                status_text == "Maybe"
                and self.browser_fallback is not None
                and self.config.use_playwright
            ):
                status_text, confidence, ai_analysis = await self._playwright_fallback(
                    site_name,
                    username,
                    url,
                    fetch,
                    ai_analysis,
                    status_text,
                    confidence,
                    checks["browser"],
                )
                if checks["browser"]["outcome"] == "selected":
                    details = checks["browser"]["detector"]

            # The mirror image: a block, rate limit or server error page is not
            # the site's "no such user" page, so it cannot carry "Not Found".
            if status_text == "Not Found" and http_unavailable(fetch.status):
                status_text, confidence, reason = "Maybe", min(confidence, 50), "http_unavailable"
                ai_analysis["method"] = f"{ai_analysis['method']}-http-unavailable"

            # The comparison model reads the plain pages; a rendered one would
            # differ from the control for having been rendered.
            rendered = checks["browser"]["outcome"] == "selected"

            async def compare() -> Comparison | None:
                return await self._compare_with_missing_user(
                    site_name, url_template, username, fetch, session, rate_limiter,
                    checks["control"], None if rendered else bundle.features,
                )

            # "Found" claims an account exists, and the score alone cannot carry
            # that: a page is scored on how profile-like it looks, and error
            # pages, challenge pages and empty JavaScript shells can look the part.
            if status_text == "Found":
                overruled = await overrule_found(
                    fetch.status, bundle.signals, compare if self.config.control_check else None,
                )
                if overruled is not None:
                    status_text, reason = overruled
                    confidence = 90 if status_text == "Not Found" else min(confidence, 55)
                    ai_analysis["method"] = f"{ai_analysis['method']}-{reason}"
                    reason = {
                        "http-gone": "http_gone", "http-error": "http_error",
                        "botwall-capped": "bot_wall", "same-as-missing-user": "same_as_control",
                        "unlike-an-account": "unlike_an_account",
                    }[reason]
            elif (
                status_text == "Maybe" and self.config.control_check and not rendered
                and self.detector.compare_model is not None
                and await confirm_maybe(fetch.status, bundle.signals, compare)
            ):
                status_text, confidence, reason = "Found", 65, "account_by_comparison"
                ai_analysis["method"] = f"{ai_analysis['method']}-comparison"

            control_page = self._controls.get(site_name)
            if status_text == "Found" and control_page is not None and not rendered:
                confirm_links(ai_analysis["signals"]["profile"], control_page.profile)

            if status_text in {"Found", "Not Found"} and confidence >= 85:
                label = "found" if status_text == "Found" else "not_found"
                self.fingerprints.add(site_name, label, fingerprint)

        ai_analysis["explanation"] = build_explanation(
            status_text, confidence, code=fetch.status, detector=details, initial=initial,
            checks=checks, features=ai_analysis.get("features"), reason=reason,
        )
        return {
            "site": site_name,
            "url": url,
            "final_url": fetch.final_url,
            "status": status_text,
            "code": fetch.status,
            "response_time": round(fetch.response_time, 2),
            "confidence": confidence,
            "ai_analysis": ai_analysis,
        }

    async def _playwright_fallback(
        self,
        site_name: str,
        username: str,
        url: str,
        fetch,
        ai_analysis: dict[str, Any],
        status_text: str,
        confidence: int,
        observation: dict[str, Any] | None = None,
    ) -> tuple[str, int, dict[str, Any]]:
        if observation is None:
            observation = {}
        observation.update(outcome="attempted", source="rendered")
        try:
            content, final_url = await self.browser_fallback.fetch(url)
        except Exception as exc:
            observation["outcome"] = "unavailable"
            if not self._fallback_warned:
                self._fallback_warned = True
                self.logger.warning(
                    "Browser fallback failed for %s (%s); Maybe results are "
                    "not re-checked in a browser (further failures are logged "
                    "at debug)",
                    site_name,
                    describe_error(exc),
                )
            else:
                self.logger.debug(
                    "Playwright fallback failed for %s: %s", site_name, exc
                )
            return status_text, confidence, ai_analysis

        bundle = self.extractor.extract(
            content,
            final_url,
            username,
            site_name,
            fetch.status,
            fetch.response_time,
            fetch.headers,
            fetch.redirect_count,
        )
        fingerprint = build_fingerprint(bundle.fingerprint)
        fingerprint_score = self.fingerprints.score(site_name, fingerprint)
        bundle.features["fingerprint_match_found"] = float(
            fingerprint_score["match_found"]
        )
        bundle.features["fingerprint_match_not_found"] = float(
            fingerprint_score["match_not_found"]
        )

        detection = self.detector.predict(bundle.features)
        observation["detector"] = detector_evidence(detection, "rendered")
        observation["outcome"] = "retained_http"
        if detection.confidence > confidence or detection.status != "Maybe":
            observation["outcome"] = "selected"
            return detection.status, detection.confidence, {
                "method": f"playwright-{detection.method}",
                "score": detection.score,
                "probability": detection.probability,
                "features": bundle.features,
                "signals": bundle.signals,
            }

        return status_text, confidence, ai_analysis

    @staticmethod
    def _format_url(site_name: str, url_template: str, username: str) -> str:
        return format_site_url(site_name, url_template, username)
