"""Shared fixtures: a mocked SOUND server that applies SOUND's own access rules.

No test talks to a real server. `SoundServer` answers every GET under
`BASE_URL` from a table of routes, and decides 200, 401 or 403 from the key
in the request the way SOUND's `simpleAuth` does
(`src/middleware/simpleAuth.ts`, `src/middleware/familyPlaybackAccess.ts`):

- a route outside `/api` with no guard answers anyone (`/health`);
- a limited key is refused with 403 on every route that is not on its
  allow-list, before anything else is looked at;
- a route that needs a key answers 401 without a valid one;
- an owner-only route answers a limited key 403.
"""

from collections.abc import Callable
import copy
import inspect
import json
import pathlib
import re
from typing import Any

import aiohttp
from homeassistant.const import CONF_API_KEY, CONF_URL
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
import pytest
from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)
from yarl import URL

from custom_components.streamline_sound.const import (
    CONF_KEY_SCOPE,
    DOMAIN,
    SCOPE_LIMITED,
    SCOPE_NONE,
    SCOPE_OWNER,
)

BASE_URL = "http://sound.test:51823"
# Made-up keys, kept dull on purpose so a secret scanner has nothing to find.
OWNER_KEY = "owner-owner-owner"
LIMITED_KEY = "sound_limited_limited"
STREAM_TOKEN = "header.payload.signature"
TRACK_PATH = "/music/Big Star/#1 Record/01 Feel.flac"
TRACK_PATH_ENCODED = "%2Fmusic%2FBig%20Star%2F%231%20Record%2F01%20Feel.flac"
TRACK_2_PATH = "/music/Big Star/#1 Record/02 The Ballad of El Goodo.flac"
TRACK_2_PATH_ENCODED = (
    "%2Fmusic%2FBig%20Star%2F%231%20Record%2F02%20The%20Ballad%20of%20El%20Goodo.flac"
)
COVER_HASH = "aaaa1111"
COVER_BYTES = b"not really a picture"

FIXTURES = pathlib.Path(__file__).parent / "fixtures"

# Who may read a route.
OPEN = "open"  # not behind SOUND's /api guard at all
PUBLIC = "public"  # behind the guard, public, and on the limited allow-list
PLAYBACK = "playback"  # any valid key
OWNER = "owner"  # the owner key only

NEEDS_KEY = {"error": "API key required", "hint": "Send your SOUND API key"}
OWNER_ONLY = {"error": "Owner access required"}


def load(name: str) -> dict[str, Any]:
    """Load a fixture."""
    return json.loads((FIXTURES / f"{name}.json").read_text())


class SoundServer:
    """A stand-in for a SOUND server."""

    def __init__(self, mocker: AiohttpClientMocker) -> None:
        """Answer every GET under BASE_URL."""
        self.mocker = mocker
        self.down = False
        self.owner_key = OWNER_KEY
        self.limited_keys = {LIMITED_KEY}
        self.routes: dict[str, tuple[str, Any]] = {}
        mocker.get(re.compile(rf"^{re.escape(BASE_URL)}(/|$)"), side_effect=self._answer)
        self.route("/health", OPEN, load("health"))
        self.route("/api/library/generation", PUBLIC, load("generation"))
        self.route("/api/status", PLAYBACK, load("status"))
        self.route("/scan/status", OWNER, load("scan_status"))
        self.route("/api/library/stats", PLAYBACK, load("library_stats"))
        self.route("/api/library/artists", PLAYBACK, self._artists)
        self.route("/api/library/albums", PLAYBACK, load("albums_page_1"))
        self.route("/api/library/artists/Big%20Star/tracks", PLAYBACK, load("artist_tracks"))
        self.route(
            "/api/library/albums/Big%20Star%3A%3A%231%20Record/tracks",
            PLAYBACK,
            load("album_tracks"),
        )
        self.route("/api/library/recently-added", PLAYBACK, load("recently_added"))
        self.route(f"/api/v1/tracks/{TRACK_PATH_ENCODED}/artifacts", PLAYBACK, self._artifacts)
        self.route(f"/api/v1/tracks/{TRACK_2_PATH_ENCODED}/artifacts", PLAYBACK, self._artifacts)
        # SOUND serves covers to anyone (`simpleAuth.ts:409-430`).
        self.route(f"/api/sound/artwork/{COVER_HASH}", PUBLIC, COVER_BYTES)

    def route(self, raw_path: str, access: str, payload: Any) -> None:
        """Set what a route answers. `payload` may be a function of (url, key)."""
        self.routes[raw_path] = (access, payload)

    def patch(self, raw_path: str, **changes: Any) -> None:
        """Change fields of a route's answer."""
        access, payload = self.routes[raw_path]
        updated = copy.deepcopy(payload)
        updated.update(changes)
        self.routes[raw_path] = (access, updated)

    def calls(self, raw_path: str | None = None) -> list[tuple[URL, dict[str, str]]]:
        """Return the requests made, each with its headers."""
        return [
            (url, headers or {})
            for _method, url, _data, headers in self.mocker.mock_calls
            if raw_path is None or url.raw_path == raw_path
        ]

    def count(self, raw_path: str) -> int:
        """Return how many times a route was asked."""
        return len(self.calls(raw_path))

    @staticmethod
    def _artists(url: URL, key: str | None) -> dict[str, Any]:
        return load(f"artists_page_{url.query.get('page', '1')}")

    @staticmethod
    def _artifacts(url: URL, key: str | None) -> dict[str, Any]:
        # SOUND writes the caller's own key into the `http-mobile` address
        # (playbackContractRoutes.ts:605).
        return json.loads(json.dumps(load("artifacts")).replace("__CALLER_KEY__", key or ""))

    async def _answer(self, method: str, url: URL, data: Any) -> AiohttpClientMockResponse:
        if self.down:
            raise aiohttp.ClientConnectionError("the server is down")
        headers = self.mocker.mock_calls[-1][3] or {}
        key = headers.get("x-api-key")
        is_owner = key == self.owner_key
        is_limited = key in self.limited_keys
        access, payload = self.routes.get(url.raw_path, (None, None))

        def reply(status: int, body: Any) -> AiohttpClientMockResponse:
            return AiohttpClientMockResponse(method=method, url=url, status=status, json=body)

        if access == OPEN:
            pass
        elif is_limited and access not in (PUBLIC, PLAYBACK):
            return reply(403, OWNER_ONLY)
        elif access == PUBLIC:
            pass
        elif not (is_owner or is_limited):
            return reply(401, NEEDS_KEY)
        elif access is None:
            return reply(404, {"error": "TRACK_NOT_FOUND"})
        if callable(payload):
            payload = payload(url, key)
        if inspect.isawaitable(payload):
            # A route that takes its time, as SOUND may.
            payload = await payload
        if isinstance(payload, Exception):
            raise payload
        if isinstance(payload, tuple):
            return reply(*payload)
        if isinstance(payload, bytes):
            return AiohttpClientMockResponse(
                method=method,
                url=url,
                status=200,
                response=payload,
                headers={"Content-Type": "image/jpeg"},
            )
        return reply(200, payload)


@pytest.fixture
def sound(aioclient_mock: AiohttpClientMocker) -> SoundServer:
    """Return a mocked SOUND server at BASE_URL."""
    return SoundServer(aioclient_mock)


def make_entry(scope: str = SCOPE_OWNER, **kwargs: Any) -> MockConfigEntry:
    """Return a config entry for the mocked server."""
    data: dict[str, Any] = {CONF_URL: BASE_URL, CONF_KEY_SCOPE: scope}
    if scope == SCOPE_OWNER:
        data[CONF_API_KEY] = OWNER_KEY
    elif scope == SCOPE_LIMITED:
        data[CONF_API_KEY] = LIMITED_KEY
    kwargs.setdefault("title", "SOUND (sound.test)")
    return MockConfigEntry(domain=DOMAIN, data=data, **kwargs)


type SetupEntry = Callable[..., Any]


@pytest.fixture
def setup_entry(hass: HomeAssistant, sound: SoundServer) -> SetupEntry:
    """Return a function that adds an entry and sets it up."""

    async def _setup(scope: str = SCOPE_OWNER, **kwargs: Any) -> MockConfigEntry:
        entry = make_entry(scope, **kwargs)
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        return entry

    return _setup


def entity_id(hass: HomeAssistant, entry: MockConfigEntry, platform: str, key: str) -> str | None:
    """Return the entity id of one of the integration's entities."""
    return er.async_get(hass).async_get_entity_id(platform, DOMAIN, f"{entry.entry_id}_{key}")


def state_of(hass: HomeAssistant, entry: MockConfigEntry, platform: str, key: str) -> str | None:
    """Return the state of one of the integration's entities, or None."""
    found = entity_id(hass, entry, platform, key)
    if found is None:
        return None
    state = hass.states.get(found)
    return state.state if state else None


__all__ = [
    "BASE_URL",
    "COVER_BYTES",
    "COVER_HASH",
    "LIMITED_KEY",
    "OWNER_KEY",
    "SCOPE_LIMITED",
    "SCOPE_NONE",
    "SCOPE_OWNER",
    "STREAM_TOKEN",
    "TRACK_2_PATH",
    "TRACK_2_PATH_ENCODED",
    "TRACK_PATH",
    "TRACK_PATH_ENCODED",
    "SoundServer",
    "entity_id",
    "load",
    "make_entry",
    "state_of",
]
