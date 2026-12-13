"""Data coordinator and page parser for Wollongong Sportsgrounds.

The listing page gives every ground's name, status and detail URL in one fetch.
Each ground's *detail* page additionally shows "Status last changed" — the time
Council last inspected/updated that ground — so for the grounds that are
actually configured we also fetch their detail page. Net cost per poll is one
listing request plus one request per configured ground.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from datetime import datetime
from html import unescape
import logging
import re

from curl_cffi import CurlError
from curl_cffi import requests as curl_requests

from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import DEFAULT_SCAN_INTERVAL, DOMAIN, OPEN_STATUS, SOURCE_URL

_LOGGER = logging.getLogger(__name__)

# Council publishes times in NSW local time.
_COUNCIL_TZ_NAME = "Australia/Sydney"
_LAST_CHANGED_FORMAT = "%d %b %Y %I:%M%p"  # e.g. "03 Jul 2026 11:51am"

# Every ground on the listing page is a "sportsgrounds__item": its name links to
# a detail page (the last path segment is a stable slug) and its status lives in
# a <span class="status">...</span>. One findall over the page yields them all.
_ITEM_RE = re.compile(
    r'sportsgrounds__name"><a href="(?P<url>[^"]+)"[^>]*>(?P<name>[^<]+)</a>'
    r'.*?<span class="status[^"]*">(?P<status>[^<]*)</span>',
    re.DOTALL,
)

# On a ground's detail page: "<em>Status last changed: </em> 03 Jul 2026 11:51am".
_LAST_CHANGED_RE = re.compile(
    r"Status last changed:\s*</em>\s*"
    r"(?P<when>\d{1,2}\s+\w{3}\s+\d{4}\s+\d{1,2}:\d{2}\s*(?:am|pm))",
    re.IGNORECASE,
)

_FETCH_TIMEOUT = 30  # seconds

# The council site sits behind Cloudflare, which blocks clients by TLS
# fingerprint (JA3/JA4), not by HTTP headers: Python's own TLS stack (aiohttp)
# gets a 403 no matter what User-Agent/headers it sends. curl_cffi performs the
# handshake with a real browser's TLS fingerprint, which Cloudflare accepts.
# "chrome" tracks a recent desktop Chrome as curl_cffi is upgraded.
_IMPERSONATE = "chrome"

# curl_cffi/impersonate already sends a browser-consistent header set; we only
# nudge the language to match a local (NSW) visitor.
_EXTRA_HEADERS = {"Accept-Language": "en-AU,en;q=0.9"}

# Minimum gap between successive requests to the council host, so a poll with
# several configured grounds trickles rather than bursts. Combined with the
# 15-minute cache this keeps our footprint on their server tiny.
_REQUEST_DELAY = 1.0


@dataclass(frozen=True)
class Ground:
    """A single sportsground and its current status."""

    slug: str
    name: str
    status: str
    url: str
    last_changed: datetime | None = None
    last_changed_raw: str | None = None

    @property
    def is_open(self) -> bool:
        """True only when the ground is fully open (not closed/partial)."""
        return self.status.strip().casefold() == OPEN_STATUS


def parse_grounds(html: str) -> dict[str, Ground]:
    """Parse the listing-page HTML into ``{slug: Ground}``."""
    grounds: dict[str, Ground] = {}
    for match in _ITEM_RE.finditer(html):
        url = unescape(match.group("url")).strip()
        slug = url.rstrip("/").rsplit("/", 1)[-1]
        if not slug:
            continue
        grounds[slug] = Ground(
            slug=slug,
            name=unescape(match.group("name")).strip(),
            status=unescape(match.group("status")).strip(),
            url=url,
        )
    return grounds


def parse_last_changed(html: str, tz) -> tuple[datetime | None, str | None]:
    """Parse "Status last changed" from a detail page into (datetime, raw)."""
    match = _LAST_CHANGED_RE.search(html)
    if not match:
        return None, None
    raw = re.sub(r"\s+", " ", match.group("when")).strip()
    try:
        naive = datetime.strptime(raw, _LAST_CHANGED_FORMAT)
    except ValueError:
        _LOGGER.debug("Could not parse 'status last changed' value: %r", raw)
        return None, raw
    return naive.replace(tzinfo=tz), raw


async def async_fetch_grounds(hass: HomeAssistant) -> dict[str, Ground]:
    """Fetch the listing page once and return the parsed grounds.

    Raises ``UpdateFailed`` if the page can't be read or no grounds parse out
    (e.g. Council changed the markup), so both the coordinator and the config
    flow can surface a clean error.
    """
    html = await _async_get_text(hass, SOURCE_URL)
    grounds = parse_grounds(html)
    if not grounds:
        raise UpdateFailed("No sportsgrounds found on the Council page")
    return grounds


def _get_text(url: str) -> str:
    """Blocking GET via curl_cffi with a browser-impersonated TLS handshake.

    Runs in the executor (``_async_get_text``) because curl_cffi is a
    synchronous libcurl binding; one fetch every 15 minutes plus a handful of
    detail pages is far too little to warrant its async session.
    """
    resp = curl_requests.get(
        url,
        impersonate=_IMPERSONATE,
        headers=_EXTRA_HEADERS,
        timeout=_FETCH_TIMEOUT,
    )
    resp.raise_for_status()
    return resp.text


async def _async_get_text(hass: HomeAssistant, url: str) -> str:
    """GET a URL and return its text, wrapping errors as UpdateFailed."""
    try:
        return await hass.async_add_executor_job(_get_text, url)
    except CurlError as err:
        raise UpdateFailed(f"Error fetching {url}: {err}") from err


class SportsgroundsCoordinator(DataUpdateCoordinator[dict[str, Ground]]):
    """Shared coordinator: one listing fetch plus a detail fetch per ground."""

    def __init__(self, hass: HomeAssistant) -> None:
        """Initialise the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=DEFAULT_SCAN_INTERVAL,
        )
        # Slugs of the grounds that are actually configured; only these have
        # their detail page fetched for the "last changed" timestamp.
        self._slugs: set[str] = set()
        self._tz = None

    def register_ground(self, slug: str) -> None:
        """Start tracking a configured ground's detail page."""
        self._slugs.add(slug)

    def unregister_ground(self, slug: str) -> None:
        """Stop tracking a ground once its entry is removed."""
        self._slugs.discard(slug)

    async def _async_update_data(self) -> dict[str, Ground]:
        """Fetch the listing, then enrich configured grounds with last-changed."""
        grounds = await async_fetch_grounds(self.hass)

        slugs = [slug for slug in self._slugs if slug in grounds]
        if not slugs:
            return grounds

        if self._tz is None:
            self._tz = await dt_util.async_get_time_zone(_COUNCIL_TZ_NAME)

        # Fetch detail pages one at a time with a delay between them, rather than
        # firing them all at once — polite to the host and less bot-like.
        previous = self.data or {}
        for slug in slugs:
            await asyncio.sleep(_REQUEST_DELAY)
            try:
                when, raw = await self._async_fetch_last_changed(grounds[slug].url)
                grounds[slug] = replace(
                    grounds[slug], last_changed=when, last_changed_raw=raw
                )
            except (UpdateFailed, CurlError) as err:
                # A transient detail-page error: keep the last known value
                # rather than blanking the timestamp for one poll.
                _LOGGER.debug("Detail fetch failed for %s: %s", slug, err)
                if prev := previous.get(slug):
                    grounds[slug] = replace(
                        grounds[slug],
                        last_changed=prev.last_changed,
                        last_changed_raw=prev.last_changed_raw,
                    )
        return grounds

    async def _async_fetch_last_changed(
        self, url: str
    ) -> tuple[datetime | None, str | None]:
        """Fetch a ground's detail page and parse its last-changed time."""
        html = await _async_get_text(self.hass, url)
        return parse_last_changed(html, self._tz)
