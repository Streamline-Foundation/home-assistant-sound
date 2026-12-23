"""Tests for diagnostics."""

import json
from typing import Any

from homeassistant.core import HomeAssistant
from pytest_homeassistant.components.diagnostics import get_diagnostics_for_config_entry
from pytest_homeassistant.typing import ClientSessionGenerator

from custom_components.streamline_sound.const import SCOPE_OWNER

from .conftest import BASE_URL, OWNER_KEY


async def test_diagnostics_hold_nothing_private(
    hass: HomeAssistant, hass_client: ClientSessionGenerator, setup_entry: Any
) -> None:
    """The download has the facts a maintainer needs and none of the private ones."""
    entry = await setup_entry(SCOPE_OWNER)
    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)

    assert diagnostics["entry_data"] == {
        "url": "**REDACTED**",
        "api_key": "**REDACTED**",
        "key_scope": "owner",
    }
    assert diagnostics["data"]["online"] is True
    assert diagnostics["data"]["version"] == "1.4.67"
    assert diagnostics["data"]["tracks"] == 1240
    assert diagnostics["health"] == {
        "status": "ok",
        "version": "1.4.67",
        "degraded": [],
        "uptime": 86400.5,
        "services": {
            "database": "ok",
            "dlna": "unreachable",
            "sharp": "ok",
            "tunnel": "configured",
        },
        "library": {"tracks": 1234},
    }

    text = json.dumps(diagnostics)
    for private in (
        OWNER_KEY,  # the key
        "sound.test",  # where the server is
        BASE_URL,
        "private-folder",  # the last scanned folder, from /health
        "172.20.0.2",  # the address DLNA advertises, from /health
    ):
        assert private not in text
