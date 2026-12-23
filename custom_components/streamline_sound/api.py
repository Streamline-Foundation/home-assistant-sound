"""Client for the HTTP API of a SOUND music server.

This module imports nothing from Home Assistant, so it can move into a
library of its own later.

Three rules shape it:

- A key is sent only to the routes that need one. SOUND refuses a limited
  key on any route outside that key's allow-list, public routes included, so
  the public reads go out with no key at all.
- Nothing here asks SOUND to do work on a timer. The polled routes
  (`/health`, `/api/library/generation`, `/scan/status`) read values SOUND
  already holds in memory.
- A stream address handed to a speaker never carries the configured key.
  `select_stream` only returns addresses that carry SOUND's stream token,
  which is good for one track for two hours.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qsl, quote, urlsplit

import aiohttp
from yarl import URL

STATUS_TIMEOUT = 10
BROWSE_TIMEOUT = 30

QUALITY_LOSSLESS = "lossless"
QUALITY_HIGH = "high"
QUALITY_LOW = "low"
QUALITIES = (QUALITY_HIGH, QUALITY_LOSSLESS, QUALITY_LOW)

# The stream ids of SOUND's artifacts answer that may be handed to a speaker,
# best first, for each quality. All of them are plain HTTP and carry the
# stream token in `?token=`. `http-mobile` is never listed: its address
# carries the caller's own key. The HLS and LAN entries are left out too:
# they put the token in a parameter named `key` or `apiKey`.
_STREAM_ORDER: dict[str, tuple[str, ...]] = {
    QUALITY_LOSSLESS: ("http-lossless", "http-high", "http-low"),
    QUALITY_HIGH: ("http-high", "http-low"),
    QUALITY_LOW: ("http-low", "http-high"),
}

# Query parameters SOUND reads a key from. An address that has one of them is
# never given to a speaker, whatever it holds.
_KEY_PARAMETERS = frozenset({"key", "api_key", "apikey"})

MAX_PAGE_SIZE = 200


class SoundError(Exception):
    """Something went wrong talking to SOUND."""


class SoundConnectionError(SoundError):
    """SOUND could not be reached, or did not answer in time."""


class SoundAuthError(SoundError):
    """SOUND refused the key (401)."""


class SoundForbiddenError(SoundError):
    """The key is valid but may not use this route (403)."""


class SoundNotFoundError(SoundError):
    """SOUND does not know what was asked for (404)."""


class SoundResponseError(SoundError):
    """SOUND answered with something this client does not understand."""


@dataclass(frozen=True, slots=True)
class Stream:
    """A playable address for one track."""

    url: str
    mime: str
    stream_id: str


def normalize_base_url(value: str) -> str:
    """Return the address of a SOUND server in one canonical spelling.

    Raises ValueError when the value is not an http or https address.
    """
    text = value.strip()
    if "://" not in text:
        text = f"http://{text}"
    parts = urlsplit(text)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("not an http or https address")
    if parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError("an address with credentials, a query or a fragment")
    host = parts.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    port = f":{parts.port}" if parts.port else ""
    path = parts.path.rstrip("/")
    return f"{parts.scheme}://{host}{port}{path}"


def segment(value: str) -> str:
    """Encode one path segment, so a name with a slash stays one segment."""
    return quote(value, safe="")


class SoundClient:
    """Read a SOUND server over HTTP."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        base_url: str,
        api_key: str | None = None,
    ) -> None:
        """Set up the client. `base_url` is a normalized address."""
        self._session = session
        self._base_url = base_url
        self._api_key = api_key or None

    @property
    def base_url(self) -> str:
        """The address this client talks to."""
        return self._base_url

    @property
    def has_key(self) -> bool:
        """Whether a key is configured."""
        return self._api_key is not None

    async def _get(
        self,
        path: str,
        *,
        auth: bool,
        params: dict[str, str | int] | None = None,
        time_limit: float = STATUS_TIMEOUT,
    ) -> dict[str, Any]:
        """GET a JSON object. `path` is already encoded."""
        headers = {"Accept": "application/json"}
        if auth:
            if self._api_key is None:
                raise SoundAuthError("no key is configured")
            headers["x-api-key"] = self._api_key
        url = URL(f"{self._base_url}{path}", encoded=True)
        try:
            async with (
                asyncio.timeout(time_limit),
                self._session.get(
                    url, headers=headers, params=params, allow_redirects=False
                ) as response,
            ):
                status = response.status
                if status == 401:
                    raise SoundAuthError("the key was refused")
                if status == 403:
                    raise SoundForbiddenError("the key may not use this route")
                if status == 404:
                    raise SoundNotFoundError("not found")
                if status != 200:
                    raise SoundResponseError(f"unexpected status {status}")
                try:
                    data = await response.json(content_type=None)
                except ValueError as err:
                    raise SoundResponseError("the answer is not JSON") from err
        except TimeoutError as err:
            raise SoundConnectionError("no answer in time") from err
        except aiohttp.ClientError as err:
            raise SoundConnectionError(type(err).__name__) from err
        if not isinstance(data, dict):
            raise SoundResponseError("the answer is not a JSON object")
        return data

    # Status. Public routes: sent without a key.

    async def get_health(self) -> dict[str, Any]:
        """Return `/health`. It answers from memory and never reads the library."""
        data = await self._get("/health", auth=False)
        if not isinstance(data.get("services"), dict) or not isinstance(data.get("library"), dict):
            raise SoundResponseError("this does not look like a SOUND server")
        return data

    async def get_generation(self) -> dict[str, Any]:
        """Return the scan counter and the time the last scan finished."""
        data = await self._get("/api/library/generation", auth=False)
        if "libraryGeneration" not in data:
            raise SoundResponseError("no scan counter in the answer")
        return data

    # Status. Routes that need a key.

    async def get_status(self) -> dict[str, Any]:
        """Return `/api/status`. Any key SOUND accepts may read it."""
        return await self._get("/api/status", auth=True)

    async def get_scan_status(self) -> dict[str, Any]:
        """Return whether a scan is running. Owner key only."""
        return await self._get("/scan/status", auth=True)

    async def get_library_stats(self) -> dict[str, Any]:
        """Return the library counts, from SOUND's library cache."""
        return await self._get("/api/library/stats", auth=True, time_limit=BROWSE_TIMEOUT)

    # Browse. Asked only when a person opens the media browser.

    async def get_artists(self, page: int, limit: int = MAX_PAGE_SIZE) -> dict[str, Any]:
        """Return one page of artists."""
        return await self._get(
            "/api/library/artists",
            auth=True,
            params={"page": page, "limit": limit},
            time_limit=BROWSE_TIMEOUT,
        )

    async def get_albums(self, page: int, limit: int = MAX_PAGE_SIZE) -> dict[str, Any]:
        """Return one page of albums, singles left out."""
        return await self._get(
            "/api/library/albums",
            auth=True,
            params={"page": page, "limit": limit, "singles": "exclude"},
            time_limit=BROWSE_TIMEOUT,
        )

    async def get_artist_tracks(self, artist: str) -> dict[str, Any]:
        """Return every track of one artist."""
        return await self._get(
            f"/api/library/artists/{segment(artist)}/tracks",
            auth=True,
            time_limit=BROWSE_TIMEOUT,
        )

    async def get_album_tracks(self, artist: str, album: str) -> dict[str, Any]:
        """Return the tracks of one album. SOUND's album key is `artist::album`."""
        return await self._get(
            f"/api/library/albums/{segment(f'{artist}::{album}')}/tracks",
            auth=True,
            time_limit=BROWSE_TIMEOUT,
        )

    async def get_recently_added(self, limit: int = 100) -> dict[str, Any]:
        """Return the tracks added most recently."""
        return await self._get(
            "/api/library/recently-added",
            auth=True,
            params={"limit": limit},
            time_limit=BROWSE_TIMEOUT,
        )

    # Play.

    async def get_artifacts(self, track_id: str) -> dict[str, Any]:
        """Return a track's playback details, with freshly signed addresses."""
        return await self._get(
            f"/api/v1/tracks/{segment(track_id)}/artifacts",
            auth=True,
            time_limit=BROWSE_TIMEOUT,
        )

    def artwork_url(self, artwork_hash: str | None) -> str | None:
        """Return the address of a cover. SOUND serves covers without a key."""
        if not artwork_hash:
            return None
        return f"{self._base_url}/api/sound/artwork/{segment(artwork_hash)}"

    def select_stream(self, artifacts: dict[str, Any], quality: str) -> Stream:
        """Pick the address a speaker gets for a track.

        Raises SoundResponseError when SOUND offered none that is safe to
        hand out.
        """
        offered: dict[str, dict[str, Any]] = {}
        for entry in artifacts.get("streams") or []:
            if isinstance(entry, dict) and isinstance(entry.get("id"), str):
                offered[entry["id"]] = entry
        for stream_id in _STREAM_ORDER.get(quality, _STREAM_ORDER[QUALITY_HIGH]):
            entry = offered.get(stream_id)
            if entry is None:
                continue
            url = entry.get("url")
            if isinstance(url, str) and self._safe_for_a_speaker(url):
                mime = entry.get("mime")
                return Stream(
                    url=url,
                    mime=mime if isinstance(mime, str) and mime else "audio/mpeg",
                    stream_id=stream_id,
                )
        raise SoundResponseError("SOUND offered no address that is safe to hand out")

    def _safe_for_a_speaker(self, url: str) -> bool:
        """Whether an address can leave Home Assistant.

        It must be http or https, carry a stream token, carry no key
        parameter, and not contain the configured key anywhere.
        """
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            return False
        if self._api_key and self._api_key in url:
            return False
        names = {name.lower() for name, _ in parse_qsl(parts.query, keep_blank_values=True)}
        if names & _KEY_PARAMETERS:
            return False
        return "token" in names
