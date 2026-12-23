"""The Streamline SOUND integration."""

from homeassistant.const import CONF_API_KEY, CONF_URL, Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import SoundClient
from .const import DOMAIN, MANUFACTURER, MODEL
from .coordinator import SoundConfigEntry, SoundCoordinator

PLATFORMS: list[Platform] = [Platform.BINARY_SENSOR, Platform.SENSOR]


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


async def async_unload_entry(hass: HomeAssistant, entry: SoundConfigEntry) -> None:
    """Unload a config entry."""
    await hass.config_entries.async_unload_platforms_or_raise(entry, PLATFORMS)
