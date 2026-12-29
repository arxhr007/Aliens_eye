"""Browser-like retries: only for blocked answers, never past the network guard."""

import logging

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from aliens_eye.core import impersonate
from aliens_eye.core.config import ScannerConfig
from aliens_eye.core.http import FetchResult, fetch_url
from aliens_eye.core.rate_limit import DomainRateLimiter
from aliens_eye.core.sites import SiteRequest

PROFILE = "<html><head><title>alice</title></head><body>profile of alice</body></html>"


def result(status, content="", error=None, via="http"):
    return FetchResult("https://site.example/alice", "https://site.example/alice", status, content,
                       0.1, {}, error, 0, via)


@pytest.fixture
def server_answers(monkeypatch):
    """The plain fetch answers with whatever the test sets."""
    answer = {"value": result(200, PROFILE)}

    async def plain(session, url, config, limiter, log):
        return answer["value"]

    monkeypatch.setattr("aliens_eye.core.http._fetch_plain", plain)
    return answer


@pytest.fixture
def browser_answers(monkeypatch):
    """The browser-like retry answers with whatever the test sets; calls are recorded."""
    state = {"value": result(200, PROFILE, via="impersonated"), "calls": []}

    async def retry(url, **options):
        state["calls"].append((url, options))
        return state["value"]

    monkeypatch.setattr(impersonate, "fetch_like_browser", retry)
    return state


async def fetch(config=None):
    return await fetch_url(None, "https://site.example/alice", config or ScannerConfig(retries=0, rate_limit_delay=0.0),
                           DomainRateLimiter(), logging.getLogger("test"))


@pytest.mark.parametrize("status", [401, 403, 429, 503])
async def test_a_blocked_answer_is_asked_again_like_a_browser(server_answers, browser_answers, status, logger):
    server_answers["value"] = result(status, "Access denied")
    got = await fetch_url(None, "https://site.example/alice", ScannerConfig(retries=0, rate_limit_delay=0.0),
                          DomainRateLimiter(), logger)
    assert got.status == 200 and got.via == "impersonated" and "alice" in got.content
    assert len(browser_answers["calls"]) == 1


async def test_a_dropped_connection_is_asked_again(server_answers, browser_answers, logger):
    server_answers["value"] = result(0, error="Connection reset by peer")
    got = await fetch_url(None, "https://site.example/alice", ScannerConfig(retries=0, rate_limit_delay=0.0),
                          DomainRateLimiter(), logger)
    assert got.via == "impersonated"


async def test_a_second_block_keeps_the_first_answer(server_answers, browser_answers, logger):
    server_answers["value"] = result(403, "Access denied")
    browser_answers["value"] = result(403, "Still denied", via="impersonated")
    got = await fetch_url(None, "https://site.example/alice", ScannerConfig(retries=0, rate_limit_delay=0.0),
                          DomainRateLimiter(), logger)
    assert got.status == 403 and got.via == "http" and got.content == "Access denied"


async def test_a_failed_retry_keeps_the_first_answer(server_answers, browser_answers, logger):
    server_answers["value"] = result(403, "Access denied")
    browser_answers["value"] = None
    got = await fetch_url(None, "https://site.example/alice", ScannerConfig(retries=0, rate_limit_delay=0.0),
                          DomainRateLimiter(), logger)
    assert got.via == "http" and got.status == 403


@pytest.mark.parametrize("status", [200, 404, 410, 302, 500])
async def test_ordinary_answers_are_never_retried(server_answers, browser_answers, status, logger):
    server_answers["value"] = result(status, "page")
    got = await fetch_url(None, "https://site.example/alice", ScannerConfig(retries=0, rate_limit_delay=0.0),
                          DomainRateLimiter(), logger)
    assert got.status == status and not browser_answers["calls"]


async def test_turned_off_or_through_socks_it_never_runs(server_answers, browser_answers, logger):
    server_answers["value"] = result(403, "Access denied")
    for config in (
        ScannerConfig(retries=0, rate_limit_delay=0.0, impersonate=False),
        ScannerConfig(retries=0, rate_limit_delay=0.0, proxy="socks5://127.0.0.1:9050"),
    ):
        got = await fetch_url(None, "https://site.example/alice", config, DomainRateLimiter(), logger)
        assert got.status == 403
    assert not browser_answers["calls"]


async def test_the_site_request_policy_and_http_proxy_are_passed_on(server_answers, browser_answers, logger):
    server_answers["value"] = result(403)
    request = SiteRequest("https://api.site.example/alice", {"Accept": "application/json"}, False, "latin-1")
    config = ScannerConfig(retries=0, rate_limit_delay=0.0, request=request, proxy="http://proxy.example:8080")
    await fetch_url(None, "https://site.example/alice", config, DomainRateLimiter(), logger)
    _, options = browser_answers["calls"][0]
    assert options["headers"] == {"Accept": "application/json"}
    assert options["follow_redirects"] is False and options["encoding"] == "latin-1"
    assert options["proxy"] == "http://proxy.example:8080"


def test_only_refusals_count_as_blocks():
    assert impersonate.is_blocked(result(403))
    assert impersonate.is_blocked(result(0, error="Server disconnected"))
    assert not impersonate.is_blocked(result(0, error="host does not resolve"))
    assert not impersonate.is_blocked(result(408, error="timeout"))
    assert not impersonate.is_blocked(result(404))


# --- the guard, with a stand-in for curl_cffi --------------------------------------


class FakeResponse:
    def __init__(self, status, body=b"", headers=None):
        self.status_code, self._body, self.headers = status, body, headers or {}
        self.charset = None

    async def aiter_content(self):
        for start in range(0, len(self._body), 4):
            yield self._body[start:start + 4]

    async def aclose(self):
        pass


class FakeSession:
    pages: dict = {}
    seen: list = []

    def __init__(self, impersonate=None, curl_options=None):
        self.options = curl_options

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def request(self, method, url, **kwargs):
        FakeSession.seen.append((url, kwargs.get("headers"), self.options))
        return FakeSession.pages[url]


class FakeOpt:
    RESOLVE = "RESOLVE"


@pytest.fixture
def fake_curl(monkeypatch):
    FakeSession.pages, FakeSession.seen = {}, []
    monkeypatch.setattr(impersonate, "_session_class", lambda: (FakeSession, FakeOpt))
    addresses = {"site.example": "93.184.215.14", "other.example": "93.184.215.15", "intranet.example": "10.0.0.5"}

    async def resolve(host, port, allow_private):
        address = addresses.get(host)
        if address is None or (not allow_private and not impersonate.is_public_ip(address)):
            return None
        return address

    monkeypatch.setattr(impersonate, "_public_address", resolve)
    return FakeSession


async def test_the_checked_address_is_the_one_connected_to(fake_curl):
    fake_curl.pages["https://site.example/alice"] = FakeResponse(200, PROFILE.encode())
    got = await impersonate.fetch_like_browser("https://site.example/alice", timeout=5, max_bytes=10_000)
    assert got.status == 200 and got.via == "impersonated" and got.content == PROFILE
    assert fake_curl.seen[0][2] == {"RESOLVE": ["site.example:443:93.184.215.14"]}


async def test_a_private_address_is_never_fetched(fake_curl):
    fake_curl.pages["https://intranet.example/alice"] = FakeResponse(200, b"secret")
    assert await impersonate.fetch_like_browser("https://intranet.example/alice", timeout=5, max_bytes=100) is None
    assert not fake_curl.seen


async def test_a_redirect_to_a_private_address_is_refused(fake_curl):
    fake_curl.pages["https://site.example/alice"] = FakeResponse(302, headers={"location": "https://intranet.example/x"})
    assert await impersonate.fetch_like_browser("https://site.example/alice", timeout=5, max_bytes=100) is None
    assert [url for url, *_ in fake_curl.seen] == ["https://site.example/alice"]


async def test_headers_do_not_follow_a_redirect_to_another_site(fake_curl):
    fake_curl.pages["https://site.example/alice"] = FakeResponse(302, headers={"location": "https://other.example/alice"})
    fake_curl.pages["https://other.example/alice"] = FakeResponse(200, b"ok")
    got = await impersonate.fetch_like_browser(
        "https://site.example/alice", timeout=5, max_bytes=100, headers={"Authorization": "x"},
    )
    assert got.final_url == "https://other.example/alice" and got.redirect_count == 1
    assert fake_curl.seen[0][1] == {"Authorization": "x"} and fake_curl.seen[1][1] is None
    assert fake_curl.seen[1][2] == {"RESOLVE": ["other.example:443:93.184.215.15"]}


async def test_the_body_is_capped_and_decoded_as_asked(fake_curl):
    fake_curl.pages["https://site.example/alice"] = FakeResponse(200, "café".encode("latin-1") * 50)
    got = await impersonate.fetch_like_browser(
        "https://site.example/alice", timeout=5, max_bytes=12, encoding="latin-1",
    )
    assert got.content == "cafécafécafé"


async def test_only_http_and_https_are_fetched(fake_curl):
    for url in ("file:///etc/passwd", "ftp://site.example/alice", "https:///nohost"):
        assert await impersonate.fetch_like_browser(url, timeout=5, max_bytes=100) is None
    assert not fake_curl.seen


async def test_through_a_proxy_nothing_is_pinned(fake_curl):
    fake_curl.pages["https://site.example/alice"] = FakeResponse(200, b"ok")
    await impersonate.fetch_like_browser("https://site.example/alice", timeout=5, max_bytes=100, proxy="http://p:1")
    assert fake_curl.seen[0][2] == {}


async def test_an_unloadable_curl_turns_retries_off_once(monkeypatch, caplog):
    import builtins

    real_import = builtins.__import__

    def refuse(name, *args, **kwargs):
        if name.startswith("curl_cffi"):
            raise ImportError("no wheel for this platform")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(impersonate, "_unavailable_reason", None)
    monkeypatch.setattr(builtins, "__import__", refuse)
    with caplog.at_level("WARNING"):
        assert await impersonate.fetch_like_browser("https://site.example/a", timeout=5, max_bytes=10) is None
        assert await impersonate.fetch_like_browser("https://site.example/b", timeout=5, max_bytes=10) is None
    assert sum("curl_cffi could not be loaded" in r.message for r in caplog.records) == 1


# --- the real library, against a local server ------------------------------------


@pytest.fixture
async def local_server():
    app = web.Application()

    async def page(request):
        return web.Response(text=PROFILE, content_type="text/html",
                            headers={"X-Seen-UA": request.headers.get("User-Agent", "")})

    async def hop(request):
        raise web.HTTPFound("/page")

    app.router.add_get("/page", page)
    app.router.add_get("/hop", hop)
    server = TestServer(app, host="127.0.0.1")
    await server.start_server()
    yield server
    await server.close()


async def test_real_curl_fetches_with_a_browser_identity(local_server):
    pytest.importorskip("curl_cffi")
    assert impersonate._unavailable_reason is None
    got = await impersonate.fetch_like_browser(
        f"http://127.0.0.1:{local_server.port}/hop", timeout=10, max_bytes=100_000, allow_private=True,
    )
    assert got is not None, "curl_cffi could not fetch from the local server"
    assert got.status == 200 and got.content == PROFILE and got.redirect_count == 1
    assert "Chrome" in got.headers.get("X-Seen-UA", got.headers.get("x-seen-ua", ""))


async def test_real_curl_refuses_the_local_server_without_permission(local_server):
    pytest.importorskip("curl_cffi")
    got = await impersonate.fetch_like_browser(
        f"http://127.0.0.1:{local_server.port}/page", timeout=10, max_bytes=100_000,
    )
    assert got is None


async def test_the_aiohttp_path_is_untouched_for_a_normal_page(local_server, logger):
    async with aiohttp.ClientSession() as session:
        got = await fetch_url(session, f"http://127.0.0.1:{local_server.port}/page",
                              ScannerConfig(retries=0, rate_limit_delay=0.0), DomainRateLimiter(), logger)
    assert got.status == 200 and got.via == "http"


CHALLENGE = "<html><head><title>Client Challenge</title></head><body>One moment</body></html>"


async def test_a_challenge_sent_with_success_is_asked_again(server_answers, browser_answers, logger):
    server_answers["value"] = result(200, CHALLENGE)
    assert (await fetch()).via == "impersonated"
    browser_answers["value"] = result(200, CHALLENGE, via="impersonated")
    assert (await fetch()).via == "http"


def test_a_profile_that_mentions_a_challenge_is_not_one():
    assert impersonate.is_challenge(result(200, CHALLENGE))
    assert not impersonate.is_challenge(result(200, "<title>My client challenge diary</title>Just a moment"))


async def test_a_site_can_be_asked_like_a_browser_first(server_answers, browser_answers, logger):
    url = "https://site.example/alice"
    config = ScannerConfig(retries=0, rate_limit_delay=0.0, request=SiteRequest(url, browser_like=True))
    assert (await fetch(config)).via == "impersonated"
    browser_answers["value"] = None
    assert (await fetch(config)).via == "http"
    assert len(browser_answers["calls"]) == 2       # a failed first try is not repeated
    config.impersonate = False
    assert (await fetch(config)).via == "http"
    assert len(browser_answers["calls"]) == 2


def test_requests_recorded_before_the_browser_field_keep_their_identity():
    import json
    from hashlib import sha256

    old = {"url": "https://site.example/a", "headers": {}, "follow_redirects": True, "encoding": None}
    plain = SiteRequest("https://site.example/a")
    assert plain.identity == sha256(json.dumps(old, sort_keys=True).encode()).hexdigest()
    assert SiteRequest("https://site.example/a", browser_like=True).identity != plain.identity
