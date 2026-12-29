"""A second request, sent the way a browser sends it, for sites that refused the first.

Many sites answer a script with 403 before reading what it asked for: they look
at how the TLS and HTTP/2 connection was made, and aiohttp's handshake does not
look like a browser's. ``curl_cffi`` drives a build of curl that makes the same
handshake Chrome makes. A scan uses it only to ask once more where the first
answer was a block, so ordinary sites are fetched exactly as before.

The page that comes back is judged by the same rules and checks as any other.
A browser-shaped request changes what the site agrees to show, not how the
answer is read.

The safeguards of :mod:`aliens_eye.core.netguard` apply here too: http(s) only,
redirects followed by hand with every hop checked, and the address that was
checked is the one connected to (curl's resolve list pins it), so a hostile DNS
answer cannot steer the request somewhere private.
"""

from __future__ import annotations

import asyncio
import logging
import re
import socket
import time
from urllib.parse import urljoin, urlparse

from .http import FetchResult
from .netguard import ALLOWED_SCHEMES, MAX_REDIRECTS, is_public_ip

#: Answers that mean "not for you", not "no such page": worth asking again.
BLOCKED_CODES = frozenset({401, 403, 429, 503})
#: The browser the handshake imitates; curl_cffi maps it to its newest Chrome.
BROWSER = "chrome"
_REDIRECTS = {301, 302, 303, 307, 308}

_log = logging.getLogger(__name__)
_unavailable_reason: str | None = None


def is_blocked(result: FetchResult) -> bool:
    """Whether ``result`` is a refusal another kind of client might get past."""
    if result.error:
        text = result.error.lower()
        return any(word in text for word in ("reset", "refused", "disconnected", "ssl", "tls", "handshake"))
    return result.status in BLOCKED_CODES


def _session_class():
    """curl_cffi's AsyncSession, or None when it cannot be loaded here."""
    global _unavailable_reason
    if _unavailable_reason is not None:
        return None
    try:
        import warnings

        from curl_cffi import CurlOpt
        from curl_cffi.requests import AsyncSession

        # On Windows the default event loop lacks add_reader; curl_cffi then
        # starts a helper thread and warns about it on every new session. The
        # helper works, and the warning would print into the scan output.
        warnings.filterwarnings("ignore", message=".*Proactor event loop.*")
    except Exception as exc:  # noqa: BLE001 - a missing or broken wheel must not stop a scan
        _unavailable_reason = f"{type(exc).__name__}: {exc}"
        _log.warning(
            "Browser-like retries are off: curl_cffi could not be loaded (%s). "
            "Blocked sites stay Maybe.", _unavailable_reason,
        )
        return None
    return AsyncSession, CurlOpt


async def _public_address(host: str, port: int, allow_private: bool) -> str | None:
    """One address to connect to, if every address the name has is allowed."""
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return None
    addresses = [info[4][0] for info in infos]
    if not addresses or (not allow_private and not all(is_public_ip(a) for a in addresses)):
        return None
    # IPv4 first: it needs no brackets in curl's resolve entry and is the
    # family every host here can reach.
    addresses.sort(key=lambda a: ":" in a)
    return addresses[0]


def _pin(host: str, port: int, address: str) -> str:
    return f"{host}:{port}:{f'[{address}]' if ':' in address else address}"


#: Titles of the pages that check the visitor before showing the site.
_CHALLENGE_TITLES = (
    "client challenge", "checking your browser", "just a moment", "browser verification", "validating browser",
)
_TITLE_RE = re.compile(r"<title[^>]*>([^<]*)", re.IGNORECASE)


def is_challenge(result: FetchResult) -> bool:
    """Whether a page that arrived with HTTP 200 only checks the visitor's browser."""
    title = _TITLE_RE.search(result.content)
    return bool(title) and title.group(1).strip().lower().startswith(_CHALLENGE_TITLES)


async def fetch_like_browser(
    url: str,
    *,
    timeout: float,
    max_bytes: int,
    headers: dict[str, str] | None = None,
    follow_redirects: bool = True,
    encoding: str | None = None,
    proxy: str | None = None,
    allow_private: bool = False,
) -> FetchResult | None:
    """GET ``url`` with a browser's handshake. None when it could not be done safely.

    Never raises. ``proxy`` (http/https only) does its own resolving, so no
    address is pinned through it; the URL and every hop are still checked.
    """
    loaded = _session_class()
    if loaded is None:
        return None
    session_class, curl_opt = loaded
    started = time.monotonic()
    current = url
    try:
        for hop in range(MAX_REDIRECTS + 1):
            parsed = urlparse(current)
            host = parsed.hostname
            if parsed.scheme.lower() not in ALLOWED_SCHEMES or not host:
                return None
            port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
            address = await _public_address(host, port, allow_private)
            if address is None:
                return None
            options = {} if proxy else {curl_opt.RESOLVE: [_pin(host, port, address)]}
            async with session_class(impersonate=BROWSER, curl_options=options) as session:
                response = await session.request(
                    "GET", current, headers=headers or None, timeout=timeout,
                    allow_redirects=False, proxy=proxy, stream=True,
                )
                try:
                    if follow_redirects and response.status_code in _REDIRECTS:
                        location = response.headers.get("location")
                        if not location:
                            return None
                        destination = urljoin(current, location)
                        following = urlparse(destination)
                        if (following.scheme, following.netloc) != (parsed.scheme, parsed.netloc):
                            headers = None      # never carry a site's headers to another origin
                        current = destination
                        continue
                    body = bytearray()
                    async for chunk in response.aiter_content():
                        body.extend(chunk)
                        if len(body) >= max_bytes:
                            del body[max_bytes:]
                            break
                    charset = encoding or response.charset or "utf-8"
                    try:
                        content = bytes(body).decode(charset, errors="replace")
                    except LookupError:
                        content = bytes(body).decode("utf-8", errors="replace")
                    return FetchResult(
                        url=url, final_url=current, status=response.status_code, content=content,
                        response_time=time.monotonic() - started,
                        headers={k: v for k, v in response.headers.items()},
                        error=None, redirect_count=hop, via="impersonated",
                    )
                finally:
                    await response.aclose()
    except Exception as exc:  # noqa: BLE001 - the first answer stands if this one fails
        _log.debug("Browser-like retry failed for %s: %s", url, exc)
    return None
