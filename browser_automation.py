"""
browser_automation.py
---------------------
Handles all Playwright-based browser automation:
  - Launches a headless Chromium session (or headed for debugging).
  - Visits List-Unsubscribe URLs one at a time, with random delays.
  - Returns a simple success/failure status per URL.
"""

import asyncio
import logging
import random
from dataclasses import dataclass
from enum import Enum, auto
from typing import Callable

from playwright.async_api import (
    Browser,
    BrowserContext,
    Page,
    Playwright,
    TimeoutError as PlaywrightTimeoutError,
    async_playwright,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Result model
# ---------------------------------------------------------------------------


class VisitStatus(Enum):
    SUCCESS = auto()
    TIMEOUT = auto()
    ERROR = auto()
    SKIPPED = auto()     # Already processed (idempotency guard applied upstream)


@dataclass
class VisitResult:
    url: str
    status: VisitStatus
    detail: str = ""     # HTTP status code or exception message


# ---------------------------------------------------------------------------
# Configuration defaults
# ---------------------------------------------------------------------------

DEFAULT_TIMEOUT_MS = 30_000       # 30 s page-load timeout
DELAY_MIN_S = 3.0                 # Minimum random delay between requests
DELAY_MAX_S = 7.0                 # Maximum random delay between requests

# A realistic desktop user-agent string to reduce bot-detection.
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)


# ---------------------------------------------------------------------------
# Low-level page visitor
# ---------------------------------------------------------------------------


async def _visit_url(page: Page, url: str, timeout_ms: int) -> VisitResult:
    """
    Navigate to *url* on an already-open Playwright page and return a result.
    Handles network errors and page-load timeouts gracefully.
    """
    try:
        response = await page.goto(url, timeout=timeout_ms, wait_until="domcontentloaded")
        status_code = response.status if response else -1

        if status_code and 200 <= status_code < 400:
            logger.info("✓  %s  [HTTP %d]", url, status_code)
            return VisitResult(url=url, status=VisitStatus.SUCCESS,
                               detail=str(status_code))
        else:
            logger.warning("✗  %s  [HTTP %d]", url, status_code)
            return VisitResult(url=url, status=VisitStatus.ERROR,
                               detail=f"HTTP {status_code}")

    except PlaywrightTimeoutError:
        logger.warning("⏱  Timeout loading %s", url)
        return VisitResult(url=url, status=VisitStatus.TIMEOUT,
                           detail="Page load timeout")

    except Exception as exc:  # noqa: BLE001
        logger.warning("✗  Error loading %s: %s", url, exc)
        return VisitResult(url=url, status=VisitStatus.ERROR, detail=str(exc))


# ---------------------------------------------------------------------------
# Public automation class
# ---------------------------------------------------------------------------


class UnsubscribeBrowser:
    """
    Async context manager that owns a single Playwright browser session and
    exposes a method to visit a batch of unsubscribe URLs with realistic pacing.

    Usage:
        async with UnsubscribeBrowser(headless=True) as browser:
            result = await browser.visit(url)

    Args:
        headless:    Run browser without a visible window (default: True).
        timeout_ms:  Page-load timeout in milliseconds.
        delay_min:   Minimum seconds to wait between page visits.
        delay_max:   Maximum seconds to wait between page visits.
    """

    def __init__(
        self,
        *,
        headless: bool = True,
        timeout_ms: int = DEFAULT_TIMEOUT_MS,
        delay_min: float = DELAY_MIN_S,
        delay_max: float = DELAY_MAX_S,
    ) -> None:
        self._headless = headless
        self._timeout_ms = timeout_ms
        self._delay_min = delay_min
        self._delay_max = delay_max

        self._playwright: Playwright | None = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None

    # ------------------------------------------------------------------
    # Context manager protocol
    # ------------------------------------------------------------------

    async def __aenter__(self) -> "UnsubscribeBrowser":
        self._playwright = await async_playwright().start()
        self._browser = await self._playwright.chromium.launch(
            headless=self._headless,
            args=[
                "--no-sandbox",
                "--disable-blink-features=AutomationControlled",
            ],
        )
        self._context = await self._browser.new_context(
            user_agent=USER_AGENT,
            # Pretend to be a macOS desktop with a typical viewport.
            viewport={"width": 1280, "height": 800},
            locale="en-US",
        )
        # Mask the navigator.webdriver property to reduce bot-detection.
        await self._context.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
        )
        return self

    async def __aexit__(self, *_) -> None:
        if self._context:
            await self._context.close()
        if self._browser:
            await self._browser.close()
        if self._playwright:
            await self._playwright.stop()

    # ------------------------------------------------------------------
    # Public methods
    # ------------------------------------------------------------------

    async def visit(self, url: str) -> VisitResult:
        """
        Open a new page, navigate to *url*, and return the VisitResult.
        A new page (tab) is used for each URL so session state doesn't bleed.
        """
        assert self._context is not None, "Must be used as an async context manager."

        page: Page = await self._context.new_page()
        try:
            result = await _visit_url(page, url, self._timeout_ms)
        finally:
            await page.close()

        return result

    async def visit_many(
        self,
        urls: list[str],
        on_result: Callable[[VisitResult], None] | None = None,
    ) -> list[VisitResult]:
        """
        Visit a list of URLs sequentially with randomised inter-request delays.

        Args:
            urls:      List of URLs to visit.
            on_result: Optional callback invoked after each URL is visited.
                       Useful for streaming results to the logger/CSV writer.

        Returns:
            List of VisitResult objects in the same order as *urls*.
        """
        results: list[VisitResult] = []

        for idx, url in enumerate(urls):
            result = await self.visit(url)
            results.append(result)

            if on_result:
                on_result(result)

            # Random delay between requests — skip after the last one.
            if idx < len(urls) - 1:
                delay = random.uniform(self._delay_min, self._delay_max)
                logger.debug("Sleeping %.2f s before next request…", delay)
                await asyncio.sleep(delay)

        return results
