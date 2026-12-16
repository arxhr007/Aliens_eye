import asyncio
from urllib.parse import urlparse

# A browser holds on to memory for every page it has ever rendered, closed or not.
# Replacing its context now and then hands that memory back to the system.
RECYCLE_AFTER_PAGES = 40
CLOSE_TIMEOUT = 5.0
# How long a page that opens on an interstitial ("Just a moment...") is given
# to finish loading on its own, as it would in a person's browser. Nothing is
# clicked or solved: when the page is still a challenge after this, it is
# reported as one.
CHALLENGE_WAIT = 12.0
_STILL_CHALLENGE_JS = (
    "() => !/just a moment|checking your browser|attention required|please wait|"
    "verify you are human|one more step|security check/i.test(document.title || '')"
)


async def _stop_starter(starter) -> None:
    """Stop a Playwright whose ``start()`` never returned it.

    ``async_playwright().start()`` spawns the driver before it returns, so a
    start that fails or is cancelled part-way through leaves that driver
    running. The context manager's own exit is the only handle on it. What it
    raises does not matter here: the exception being propagated is already on
    its way out, and a Playwright that never got far enough to stop simply
    had nothing running.
    """
    try:
        await starter.__aexit__()
    except Exception:  # noqa: BLE001 - best effort cleanup on the way out
        pass


def _driver():
    """``(async_playwright, name)``: Patchright when installed, else Playwright.

    Patchright is Playwright with the automation tells removed (the
    ``navigator.webdriver`` flag, the Runtime.enable leak and similar), so a
    site's bot check sees a browser rather than a test harness. Its API is
    Playwright's, so the rest of this module does not care which one it got.
    """
    try:
        from patchright.async_api import async_playwright

        return async_playwright, "patchright"
    except ImportError:
        pass
    try:
        from playwright.async_api import async_playwright

        return async_playwright, "playwright"
    except ImportError as exc:
        raise RuntimeError("Neither Patchright nor Playwright is installed") from exc


class BrowserFallback:
    """Browser fallback for hard pages (Patchright, or Playwright).

    Starts one browser, on first use, and shows it one page at a time. Every
    document it loads, redirects included, must be on a public address; a
    page cannot steer it at the analyst's own network.
    """

    def __init__(self, timeout: float, user_agent: str) -> None:
        self.timeout = timeout
        self.user_agent = user_agent
        self._playwright = None
        self._browser = None
        self._context = None
        self._pages_in_context = 0
        self._lock = asyncio.Lock()
        self.engine: str | None = None

    async def start(self) -> None:
        async_playwright, self.engine = _driver()
        starter = async_playwright()
        try:
            # Every await of the start is inside the guard, including the
            # first: the scan's per-site deadline cancels a check wherever it
            # happens to be, and a Playwright whose start() never returned
            # keeps its driver process and pipes open with nothing holding
            # them. Each orphan is file descriptors the scan never gets back.
            self._playwright = await starter.start()
            self._browser = await self._playwright.chromium.launch(headless=True)
            self._context = await self._new_context()
        except BaseException:
            await self.close()      # never leave a half-started browser running
            await _stop_starter(starter)
            raise
        self._pages_in_context = 0

    async def close(self) -> None:
        context, browser, playwright = self._context, self._browser, self._playwright
        self._context = self._browser = self._playwright = None
        self._pages_in_context = 0
        for closer in (context and context.close, browser and browser.close,
                       playwright and playwright.stop):
            if closer is None:
                continue
            try:
                await asyncio.wait_for(closer(), CLOSE_TIMEOUT)
            except Exception:  # noqa: BLE001 - shutting down; there is nothing left to save
                pass

    async def _fresh_context(self):
        """The context to open the next page in, replaced every so many pages."""
        if self._context is None:
            await self.start()
        elif self._pages_in_context >= RECYCLE_AFTER_PAGES:
            old = self._context
            self._context = await self._new_context()
            self._pages_in_context = 0
            try:
                await asyncio.wait_for(old.close(), CLOSE_TIMEOUT)
            except Exception:  # noqa: BLE001
                pass
        return self._context

    async def _new_context(self):
        # Patchright's own user agent matches the browser it runs; replacing it
        # with ours would be the mismatch bot checks look for.
        options = {} if self.engine == "patchright" else {"user_agent": self.user_agent}
        context = await self._browser.new_context(**options)
        if hasattr(context, "route"):
            await context.route("**/*", _public_documents_only)
        return context

    async def fetch(self, url: str) -> tuple[str, str]:
        _status, content, final_url = await self.fetch_page(url)
        return content, final_url

    async def fetch_page(self, url: str) -> tuple[int, str, str]:
        """``(status, html, final_url)`` of ``url`` as the browser rendered it."""
        from .netguard import is_public_url

        if not await is_public_url(url):
            raise RuntimeError(f"not a public address: {url}")
        # Starting the browser is inside the lock: with 50 scan workers asking at
        # once, checking first and starting outside it launched one Chromium each.
        async with self._lock:
            context = await self._fresh_context()
            page = await context.new_page()
            self._pages_in_context += 1
            try:
                latest: dict[str, int] = {}
                if hasattr(page, "on"):
                    # The status of the last document the tab showed: a challenge
                    # answers 403, the page it hands over to answers 200.
                    def remember(response, page=page) -> None:
                        try:
                            if response.request.resource_type == "document" and response.frame == page.main_frame:
                                latest["status"] = response.status
                        except Exception:  # noqa: BLE001 - a status is a nicety, never a failure
                            pass

                    page.on("response", remember)
                response = await page.goto(url, wait_until="domcontentloaded", timeout=int(self.timeout * 1000))
                await _let_interstitial_finish(page)
                content = await page.content()
                final_url = page.url
                status = latest.get("status") or getattr(response, "status", 0) or 0
            finally:
                # Also on a timeout, an error, or a cancelled scan: an open page
                # stays in the browser, and a scan has hundreds of these to load.
                try:
                    await asyncio.wait_for(page.close(), CLOSE_TIMEOUT)
                except Exception:  # noqa: BLE001
                    pass
            return status, content, final_url


async def _let_interstitial_finish(page) -> None:
    """Wait, briefly, for a "Just a moment..." page to turn into the real one."""
    if not hasattr(page, "wait_for_function"):
        return
    try:
        await page.wait_for_function(_STILL_CHALLENGE_JS, timeout=int(CHALLENGE_WAIT * 1000))
        await page.wait_for_load_state("domcontentloaded", timeout=int(CHALLENGE_WAIT * 1000))
    except Exception:  # noqa: BLE001 - still a challenge: the caller reads it as one
        pass


async def _public_documents_only(route) -> None:
    """Abort any page navigation (redirects included) to a non-public address.

    Images, scripts and other subresources are left alone: they render the
    page, and the scan reads only the document.
    """
    from .netguard import is_public_url

    request = route.request
    if request.resource_type == "document" and urlparse(request.url).scheme in ("http", "https"):
        if not await is_public_url(request.url):
            await route.abort()
            return
    await route.continue_()
