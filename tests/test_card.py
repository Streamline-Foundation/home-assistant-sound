"""Tests for how the dashboard card reaches the browser.

The card is one JavaScript module inside the integration's folder. Home
Assistant serves it, and the frontend loads it on every page, so one install
brings the integration and the card. What the card does is tested in
`tests/card/`, with Node.
"""

import hashlib
import pathlib
import re
from typing import Any

from homeassistant.components.frontend import DATA_EXTRA_MODULE_URL
from homeassistant.const import CONF_URL
from homeassistant.core import HomeAssistant
from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.typing import ClientSessionGenerator

from custom_components.streamline_sound.const import CONF_KEY_SCOPE, DOMAIN, SCOPE_NONE

from .conftest import BASE_URL, SoundServer, load

CARD = (
    pathlib.Path(__file__).parent.parent
    / "custom_components"
    / DOMAIN
    / "www"
    / "streamline-sound-card.js"
)
CARD_PATH = f"/{DOMAIN}/streamline-sound-card.js"


def _card_addresses(hass: HomeAssistant) -> list[str]:
    """Return the addresses of ours the frontend loads on every page."""
    return [url for url in hass.data[DATA_EXTRA_MODULE_URL].urls if url.startswith(f"/{DOMAIN}/")]


async def test_the_card_is_served(
    hass: HomeAssistant, setup_entry: Any, hass_client_no_auth: ClientSessionGenerator
) -> None:
    """Home Assistant serves the card's file as it is on disk, as a script."""
    await setup_entry(SCOPE_NONE)
    client = await hass_client_no_auth()
    response = await client.get(CARD_PATH)
    assert response.status == 200
    assert "javascript" in response.headers["Content-Type"]
    assert await response.read() == CARD.read_bytes()
    # A file it kept would outlive an update: no long cache on this folder.
    assert "max-age" not in response.headers.get("Cache-Control", "")


async def test_the_frontend_loads_the_card(hass: HomeAssistant, setup_entry: Any) -> None:
    """Setting up a server has the frontend load the card, by an address that follows the file."""
    assert DATA_EXTRA_MODULE_URL not in hass.data or not _card_addresses(hass)
    entry = await setup_entry(SCOPE_NONE)
    fingerprint = hashlib.sha256(CARD.read_bytes()).hexdigest()[:12]
    assert _card_addresses(hass) == [f"{CARD_PATH}?v={fingerprint}"]

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert _card_addresses(hass) == []


async def test_the_card_stays_while_a_server_is_left(
    hass: HomeAssistant, setup_entry: Any, sound: SoundServer
) -> None:
    """With two servers, the card goes with the last one, not the first one removed."""
    first = await setup_entry(SCOPE_NONE)
    second = MockConfigEntry(
        domain=DOMAIN,
        title="SOUND (cabin)",
        data={CONF_URL: f"{BASE_URL}/cabin", CONF_KEY_SCOPE: SCOPE_NONE},
    )
    sound.route("/cabin/health", "open", load("health"))
    sound.route("/cabin/api/library/generation", "open", load("generation"))
    second.add_to_hass(hass)
    assert await hass.config_entries.async_setup(second.entry_id)
    await hass.async_block_till_done()
    assert len(_card_addresses(hass)) == 1

    assert await hass.config_entries.async_unload(first.entry_id)
    await hass.async_block_till_done()
    assert len(_card_addresses(hass)) == 1
    assert await hass.config_entries.async_unload(second.entry_id)
    await hass.async_block_till_done()
    assert _card_addresses(hass) == []

    # And it comes back with a server.
    assert await hass.config_entries.async_setup(first.entry_id)
    await hass.async_block_till_done()
    assert len(_card_addresses(hass)) == 1


def test_the_card_talks_to_home_assistant_only() -> None:
    """The card has no way to reach a server by itself.

    Everything it does goes through the `hass` object the dashboard hands
    it. It opens no connection of its own, so it cannot call SOUND, and no
    key or stream address has a way into it.
    """
    source = CARD.read_text()
    code = re.sub(r"/\*.*?\*/|//[^\n]*", "", source, flags=re.DOTALL)
    for forbidden in (
        "fetch(",
        "XMLHttpRequest",
        "WebSocket(",
        "EventSource",
        "sendBeacon",
        "import(",
        "x-api-key",
        "api_key",
        "apiKey",
        "/ws/player",
        "/api/search",
        "search_media",
    ):
        assert forbidden not in code, forbidden
    # It is one module with nothing to fetch besides itself.
    assert not re.search(r"^\s*import\s", code, flags=re.MULTILINE)
    # Its one timer moves the progress bar.
    assert code.count("setInterval(") == 1
    assert "setInterval(() => this._showProgress(), 1000)" in code
