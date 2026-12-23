"""Diagnostics for the Streamline SOUND integration."""

from dataclasses import asdict
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import CONF_API_KEY, CONF_URL
from homeassistant.core import HomeAssistant

from .coordinator import SoundConfigEntry

# The address says where the server is, and may be a public name.
TO_REDACT = {CONF_API_KEY, CONF_URL}


def _health_summary(health: dict[str, Any] | None) -> dict[str, Any] | None:
    """Copy the fields of `/health` that are known to hold nothing private.

    A list of what is safe, not of what is not: the answer also carries the
    last scanned folder and the address DLNA advertises, and SOUND may add
    fields later.
    """
    if health is None:
        return None
    services = health.get("services") or {}
    library = health.get("library") or {}
    return {
        "status": health.get("status"),
        "version": health.get("version"),
        "degraded": health.get("degraded"),
        "uptime": health.get("uptime"),
        "services": {name: services.get(name) for name in ("database", "dlna", "sharp", "tunnel")},
        "library": {"tracks": library.get("tracks")},
    }


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: SoundConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    coordinator = entry.runtime_data
    return {
        "entry_data": async_redact_data(dict(entry.data), TO_REDACT),
        "entry_options": dict(entry.options),
        "data": asdict(coordinator.data),
        "health": _health_summary(coordinator.last_health),
    }
