"""Binary sensors of a SOUND server."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, override

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import SCOPE_OWNER
from .coordinator import SoundConfigEntry, SoundCoordinator, SoundData
from .entity import SoundEntity

# The coordinator does all the reading.
PARALLEL_UPDATES = 0


@dataclass(frozen=True, kw_only=True)
class SoundBinarySensorEntityDescription(BinarySensorEntityDescription):
    """Describes a SOUND binary sensor."""

    is_on_fn: Callable[[SoundData], bool | None]
    # Whether SOUND gives this value only to the owner key.
    owner_only: bool = False
    # Whether the sensor has something to say while the server is down.
    needs_server: bool = True


def _has_problem(data: SoundData) -> bool:
    """Return whether SOUND reports anything wrong with itself."""
    return bool(data.problems) or data.database == "error"


BINARY_SENSORS: tuple[SoundBinarySensorEntityDescription, ...] = (
    SoundBinarySensorEntityDescription(
        key="online",
        translation_key="online",
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
        needs_server=False,
        is_on_fn=lambda data: data.online,
    ),
    SoundBinarySensorEntityDescription(
        key="problem",
        translation_key="problem",
        device_class=BinarySensorDeviceClass.PROBLEM,
        is_on_fn=_has_problem,
    ),
    SoundBinarySensorEntityDescription(
        key="scan_running",
        translation_key="scan_running",
        device_class=BinarySensorDeviceClass.RUNNING,
        owner_only=True,
        is_on_fn=lambda data: data.scan_running,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SoundConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the binary sensors of a SOUND server."""
    coordinator = entry.runtime_data
    is_owner = coordinator.key_scope == SCOPE_OWNER
    async_add_entities(
        SoundBinarySensor(coordinator, description)
        for description in BINARY_SENSORS
        if is_owner or not description.owner_only
    )


class SoundBinarySensor(SoundEntity, BinarySensorEntity):
    """A binary sensor of a SOUND server."""

    entity_description: SoundBinarySensorEntityDescription

    def __init__(
        self,
        coordinator: SoundCoordinator,
        description: SoundBinarySensorEntityDescription,
    ) -> None:
        """Initialize the binary sensor."""
        super().__init__(coordinator, description)
        self._needs_server = description.needs_server

    @property
    @override
    def is_on(self) -> bool | None:
        """Return the state."""
        return self.entity_description.is_on_fn(self.coordinator.data)

    @property
    @override
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Name what is wrong, on the Problem sensor."""
        if self.entity_description.key != "problem":
            return None
        data = self.coordinator.data
        problems = list(data.problems)
        if data.database == "error":
            problems.append("database:error")
        return {"problems": problems}
