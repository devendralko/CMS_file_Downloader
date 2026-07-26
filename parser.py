"""Website parsers and the browser-rendering layer.

This module contains:

* :func:`render_html` - fetch a JavaScript-rendered page with Playwright
  (Chromium/Firefox/WebKit), with a plain-``requests`` fallback.
* :class:`BaseParser` - the parser interface new sites plug into.
* :class:`CMSParser` - the concrete parser for the CMS monthly-enrollment page.
* :data:`PARSER_REGISTRY` and :func:`get_parser` - a tiny registry so more
  parsers (FDA, CDC, VA, …) can be added without touching the rest of the code.

Design note
-----------
The CMS page is a two-step site: a *listing* page lists one row per month, each
linking to a *detail* page whose "Downloads" section holds the real ``.zip``
file. The parser therefore exposes two methods: :meth:`find_latest_dataset`
(pick the newest row) and :meth:`extract_download_url` (find the file on the
detail page). Single-step sites can simply return the file URL directly from
:meth:`find_latest_dataset` and implement :meth:`extract_download_url` as a
pass-through.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Dict, List, Optional, Type
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

from . import config
from .logger import setup_logger
from .utils import parse_year_month, validate_url

logger = setup_logger()


# --------------------------------------------------------------------------- #
# Data model
# --------------------------------------------------------------------------- #


@dataclass
class Dataset:
    """A discovered dataset entry.

    Attributes:
        year: Four-digit publication year.
        month: Month number 1-12.
        title: Human-readable label from the page.
        page_url: URL of the detail page (or the file itself for one-step sites).
        download_url: Direct file URL once resolved, else ``None``.
    """

    year: int
    month: int
    title: str
    page_url: str
    download_url: Optional[str] = None

    @property
    def period(self) -> str:
        """Return the ``YYYY-MM`` period string."""
        return f"{self.year:04d}-{self.month:02d}"


# --------------------------------------------------------------------------- #
# Browser rendering
# --------------------------------------------------------------------------- #


def _render_with_requests(url: str, timeout: int) -> str:
    """Fallback: fetch raw HTML with ``requests`` (no JS execution)."""
    logger.info("Falling back to requests for %s", url)
    resp = requests.get(
        url, headers={"User-Agent": config.USER_AGENT}, timeout=timeout
    )
    resp.raise_for_status()
    return resp.text


def render_html(
    url: str,
    *,
    headless: bool = True,
    browser_type: str = "chromium",
    timeout: int = 60,
) -> str:
    """Return fully rendered HTML for ``url``.

    Uses Playwright to launch a browser, navigate, wait for network idle and
    return the DOM after JavaScript has executed. Handles redirects and
    dynamic content. If Playwright is unavailable or fails, falls back to a
    plain ``requests`` GET so the app still works in constrained environments.

    Args:
        url: Page to load (already validated by the caller).
        headless: Launch without a visible window.
        browser_type: ``"chromium"``, ``"firefox"`` or ``"webkit"``.
        timeout: Navigation timeout in seconds.

    Returns:
        The page HTML as a string.
    """
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        logger.warning("Playwright not installed; using requests fallback.")
        return _render_with_requests(url, timeout)

    timeout_ms = timeout * 1000
    try:
        with sync_playwright() as pw:
            engine = getattr(pw, browser_type, pw.chromium)
            browser = engine.launch(headless=headless)
            try:
                context = browser.new_context(user_agent=config.USER_AGENT)
                page = context.new_page()
                logger.info("Opening webpage: %s", url)
                page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
                # Give JS-rendered/dynamic content a chance to settle.
                try:
                    page.wait_for_load_state("networkidle", timeout=timeout_ms)
                except Exception:  # networkidle can time out on chatty pages
                    logger.debug("networkidle wait timed out; continuing.")
                html = page.content()
                logger.info("Page loaded (%d bytes of HTML).", len(html))
                return html
            finally:
                browser.close()
    except Exception as exc:  # Playwright launch/navigation failure
        logger.error("Playwright failed for %s: %s", url, exc)
        return _render_with_requests(url, timeout)


# --------------------------------------------------------------------------- #
# Parser interface
# --------------------------------------------------------------------------- #


class BaseParser(ABC):
    """Interface every site parser must implement.

    Subclasses encapsulate all site-specific knowledge (link patterns, where
    the download lives) so the downloader and scheduler stay generic.
    """

    #: Short identifier, e.g. ``"cms"``.
    name: str = "base"

    #: Hostnames this parser is designed for (used for auto-selection).
    hosts: List[str] = []

    @abstractmethod
    def find_latest_dataset(self, listing_html: str, base_url: str) -> Dataset:
        """Return the newest :class:`Dataset` found on the listing page.

        Raises:
            ValueError: If no dated dataset entries can be found.
        """

    @abstractmethod
    def extract_download_url(
        self, detail_html: str, dataset: Dataset, base_url: str
    ) -> str:
        """Return the direct file URL for ``dataset`` from its detail page."""

    # -- shared helpers ---------------------------------------------------- #

    @staticmethod
    def _soup(html: str) -> BeautifulSoup:
        """Parse ``html`` with a resilient parser."""
        try:
            return BeautifulSoup(html, "lxml")
        except Exception:  # lxml not installed
            return BeautifulSoup(html, "html.parser")


# --------------------------------------------------------------------------- #
# CMS parser
# --------------------------------------------------------------------------- #


class CMSParser(BaseParser):
    """Parser for the CMS "Monthly Enrollment by CPSC" pages.

    Listing page: rows link to ``…/monthly-enrollment-cpsc-YYYY-MM``.
    Detail page: a "Downloads" section links to
    ``https://www.cms.gov/files/zip/monthly-enrollment-cpsc-<month>-<year>.zip``.
    """

    name = "cms"
    hosts = ["cms.gov", "www.cms.gov"]

    #: Substring identifying the per-month detail links on the listing page.
    _DETAIL_MARKER = "monthly-enrollment-cpsc-"

    #: File extensions treated as valid downloadable datasets.
    _DOWNLOAD_EXTS = (".zip", ".csv", ".xlsx", ".xls")

    def find_latest_dataset(self, listing_html: str, base_url: str) -> Dataset:
        soup = self._soup(listing_html)
        candidates: Dict[str, Dataset] = {}

        for anchor in soup.find_all("a", href=True):
            href = anchor["href"]
            if self._DETAIL_MARKER not in href.lower():
                continue
            ym = parse_year_month(href)
            if ym is None:
                ym = parse_year_month(anchor.get_text(" ", strip=True))
            if ym is None:
                continue
            year, month = ym
            full_url = urljoin(base_url, href)
            title = anchor.get_text(" ", strip=True) or f"CPSC {year}-{month:02d}"
            # De-duplicate on period, keeping the first (canonical) link.
            candidates.setdefault(
                f"{year}-{month}",
                Dataset(year=year, month=month, title=title, page_url=full_url),
            )

        if not candidates:
            raise ValueError(
                "No monthly dataset links found on the listing page. "
                "The site layout may have changed."
            )

        latest = max(candidates.values(), key=lambda d: (d.year, d.month))
        logger.info(
            "Newest dataset detected: %s (%s) -> %s",
            latest.title,
            latest.period,
            latest.page_url,
        )
        return latest

    def extract_download_url(
        self, detail_html: str, dataset: Dataset, base_url: str
    ) -> str:
        soup = self._soup(detail_html)

        # Prefer links inside a "Downloads" heading/section, then fall back to
        # any archive/CSV link on the page.
        download_links: List[str] = []
        for anchor in soup.find_all("a", href=True):
            href = anchor["href"]
            if href.lower().split("?")[0].endswith(self._DOWNLOAD_EXTS):
                download_links.append(urljoin(base_url, href))

        if not download_links:
            raise ValueError(
                f"No downloadable file found on detail page {dataset.page_url}."
            )

        # If several assets exist, prefer one whose URL matches the dataset
        # period (by month name or numeric), else take the first.
        best = self._match_period(download_links, dataset) or download_links[0]
        logger.info("Resolved download URL: %s", best)
        return best

    @staticmethod
    def _match_period(urls: List[str], dataset: Dataset) -> Optional[str]:
        """Return the URL whose embedded date matches ``dataset``'s period."""
        for url in urls:
            ym = parse_year_month(url)
            if ym == (dataset.year, dataset.month):
                return url
        return None


# --------------------------------------------------------------------------- #
# Generic single-step parser (template for simple sites)
# --------------------------------------------------------------------------- #


class GenericMonthlyParser(BaseParser):
    """A best-effort parser for arbitrary monthly-dataset pages.

    Scans every anchor for downloadable files (``.csv``/``.zip``/``.xlsx``),
    parses a year/month from the URL or link text, and returns the newest. The
    detail page step is a pass-through since the file link is found directly.

    Useful as a starting point when adding a new site before writing a
    dedicated parser class.
    """

    name = "generic"
    hosts = []
    _DOWNLOAD_EXTS = (".csv", ".zip", ".xlsx", ".xls")

    def find_latest_dataset(self, listing_html: str, base_url: str) -> Dataset:
        soup = self._soup(listing_html)
        datasets: List[Dataset] = []
        for anchor in soup.find_all("a", href=True):
            href = anchor["href"]
            if not href.lower().split("?")[0].endswith(self._DOWNLOAD_EXTS):
                continue
            text = anchor.get_text(" ", strip=True)
            ym = parse_year_month(href) or parse_year_month(text)
            if ym is None:
                continue
            year, month = ym
            url = urljoin(base_url, href)
            datasets.append(
                Dataset(year, month, text or url, page_url=url, download_url=url)
            )

        if not datasets:
            raise ValueError("No dated downloadable files found on the page.")

        datasets.sort(key=lambda d: (d.year, d.month), reverse=True)
        latest = datasets[0]
        logger.info("Newest file detected: %s (%s)", latest.title, latest.period)
        return latest

    def extract_download_url(
        self, detail_html: str, dataset: Dataset, base_url: str
    ) -> str:
        if dataset.download_url:
            return dataset.download_url
        raise ValueError("Generic parser could not resolve a download URL.")


# --------------------------------------------------------------------------- #
# Registry
# --------------------------------------------------------------------------- #

#: Map parser name -> class. Register new parsers here (FDAParser, CDCParser…).
PARSER_REGISTRY: Dict[str, Type[BaseParser]] = {
    CMSParser.name: CMSParser,
    GenericMonthlyParser.name: GenericMonthlyParser,
}


def get_parser(url: str, name: Optional[str] = None) -> BaseParser:
    """Return an appropriate parser instance for ``url``.

    Selection order:
        1. Explicit ``name`` if provided and registered.
        2. Host-based auto-detection against each parser's ``hosts``.
        3. Fallback to :class:`GenericMonthlyParser`.

    Args:
        url: The target URL (used for host detection).
        name: Optional explicit parser name from the registry.
    """
    if name and name in PARSER_REGISTRY:
        return PARSER_REGISTRY[name]()

    host = urlparse(url).netloc.lower().split(":")[0]
    for parser_cls in PARSER_REGISTRY.values():
        if any(host == h or host.endswith("." + h) for h in parser_cls.hosts):
            return parser_cls()

    logger.info("No dedicated parser for host '%s'; using GenericMonthlyParser.", host)
    return GenericMonthlyParser()


def discover_latest(
    url: str,
    *,
    parser_name: Optional[str] = None,
    headless: bool = True,
    browser_type: str = "chromium",
    timeout: int = 60,
) -> Dataset:
    """End-to-end discovery: render pages and resolve the newest download URL.

    Args:
        url: Listing page URL (validated internally).
        parser_name: Optional explicit parser to use.
        headless: Playwright headless flag.
        browser_type: Playwright engine.
        timeout: Per-navigation timeout (seconds).

    Returns:
        A :class:`Dataset` with ``download_url`` populated.

    Raises:
        ValueError: On validation failure or if no dataset can be resolved.
    """
    url = validate_url(url)
    parser = get_parser(url, parser_name)
    logger.info("Using parser: %s", parser.name)

    listing_html = render_html(
        url, headless=headless, browser_type=browser_type, timeout=timeout
    )
    dataset = parser.find_latest_dataset(listing_html, url)

    if dataset.download_url:
        return dataset

    # Two-step site: render the detail page to find the file link.
    detail_html = render_html(
        dataset.page_url,
        headless=headless,
        browser_type=browser_type,
        timeout=timeout,
    )
    dataset.download_url = parser.extract_download_url(detail_html, dataset, url)
    return dataset
