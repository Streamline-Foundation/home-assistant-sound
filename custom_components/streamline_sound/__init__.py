"""The Streamline SOUND integration."""

import hashlib
from pathlib import Path

from homeassistant.components.frontend import add_extra_js_url, remove_extra_js_url
from homeassistant.components.http import StaticPathConfig
from homeassistant.const import CONF_API_KEY, CONF_URL, Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import config_validation as cv, device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.typing import ConfigType
from homeassistant.util.hass_dict import HassKey

from .api import SoundClient
from .const import CARD_FILE, CARD_URL_BASE, DOMAIN, MANUFACTURER, MODEL
from .coordinator import SoundConfigEntry, SoundCoordinator

PLATFORMS: list[Platform] = [Platform.BINARY_SENSOR, Platform.MEDIA_PLAYER, Platform.SENSOR]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

CARD_DIR = Path(__file__).parent / "www"
# The address the frontend loads the card from, set once Home Assistant
# serves it.
DATA_CARD_URL: HassKey[str] = HassKey(f"{DOMAIN}_card_url")


def _card_version() -> str:
    """Return a few characters that change whenever the card's file does.

    An install from the Marketplace can bring a new file under the same
    version number, and a browser keeps a file it already has under the same
    address. So the address carries the file's own fingerprint.
    """
    return hashlib.sha256((CARD_DIR / CARD_FILE).read_bytes()).hexdigest()[:12]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Serve the dashboard card.

    A static path cannot be taken away again, so it is added here, once for
    each run of Home Assistant, and not once for each server.
    """
    await hass.http.async_register_static_paths(
        [StaticPathConfig(CARD_URL_BASE, str(CARD_DIR), False)]
    )
    version = await hass.async_add_executor_job(_card_version)
    hass.data[DATA_CARD_URL] = f"{CARD_URL_BASE}/{CARD_FILE}?v={version}"
    return True


async def async_setup_entry(hass: HomeAssistant, entry: SoundConfigEntry) -> None:
    """Set up a SOUND server from a config entry."""
    client = SoundClient(
        async_get_clientsession(hass),
        entry.data[CONF_URL],
        entry.data.get(CONF_API_KEY),
    )
    coordinator = SoundCoordinator(hass, entry, client)
    # A server that is down does not fail the setup: reporting that it is
    # down is one of the things this integration is for.
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator

    device_registry = dr.async_get(hass)

    @callback
    def _sync_device() -> None:
        """Keep the device's version in step with the server's."""
        device_registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, entry.entry_id)},
            entry_type=dr.DeviceEntryType.SERVICE,
            manufacturer=MANUFACTURER,
            model=MODEL,
            name=entry.title,
            sw_version=coordinator.data.version,
            configuration_url=client.base_url,
        )

    _sync_device()
    entry.async_on_unload(coordinator.async_add_listener(_sync_device))

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Have the frontend load the card on every page. Home Assistant keeps an
    # address once, however many servers add it.
    add_extra_js_url(hass, hass.data[DATA_CARD_URL])


async def async_unload_entry(hass: HomeAssistant, entry: SoundConfigEntry) -> None:
    """Unload a config entry."""
    await hass.config_entries.async_unload_platforms_or_raise(entry, PLATFORMS)
    # The card goes with the last server, not with the first one removed.
    if not any(
        other.entry_id != entry.entry_id
        for other in hass.config_entries.async_loaded_entries(DOMAIN)
    ):
        remove_extra_js_url(hass, hass.data[DATA_CARD_URL])
