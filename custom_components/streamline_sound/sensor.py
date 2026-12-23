"""Sensors of a SOUND server."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import override

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import EntityCategory, UnitOfInformation, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.typing import StateType

from .const import SCOPE_NONE
from .coordinator import SoundConfigEntry, SoundData
from .entity import SoundEntity

# The coordinator does all the reading.
PARALLEL_UPDATES = 0

DLNA_STATES = ["ok", "degraded", "unreachable", "stopped"]


@dataclass(frozen=True, kw_only=True)
class SoundSensorEntityDescription(SensorEntityDescription):
    """Describes a SOUND sensor."""

    value_fn: Callable[[SoundData], StateType | datetime]
    # Whether SOUND gives this value only to a caller with a key.
    needs_key: bool = False


SENSORS: tuple[SoundSensorEntityDescription, ...] = (
    SoundSensorEntityDescription(
        key="tracks",
        translation_key="tracks",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: data.tracks,
    ),
    SoundSensorEntityDescription(
        key="albums",
        translation_key="albums",
        state_class=SensorStateClass.MEASUREMENT,
        needs_key=True,
        value_fn=lambda data: data.albums,
    ),
    SoundSensorEntityDescription(
        key="artists",
        translation_key="artists",
        state_class=SensorStateClass.MEASUREMENT,
        needs_key=True,
        value_fn=lambda data: data.artists,
    ),
    SoundSensorEntityDescription(
        key="library_size",
        translation_key="library_size",
        device_class=SensorDeviceClass.DATA_SIZE,
        native_unit_of_measurement=UnitOfInformation.BYTES,
        suggested_unit_of_measurement=UnitOfInformation.GIGABYTES,
        suggested_display_precision=1,
        state_class=SensorStateClass.MEASUREMENT,
        needs_key=True,
        value_fn=lambda data: data.library_size,
    ),
    SoundSensorEntityDescription(
        key="library_duration",
        translation_key="library_duration",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        suggested_unit_of_measurement=UnitOfTime.DAYS,
        suggested_display_precision=1,
        state_class=SensorStateClass.MEASUREMENT,
        needs_key=True,
        value_fn=lambda data: data.library_duration,
    ),
    SoundSensorEntityDescription(
        key="last_scan",
        translation_key="last_scan",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=lambda data: data.last_scan,
    ),
    SoundSensorEntityDescription(
        key="version",
        translation_key="version",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: data.version,
    ),
    SoundSensorEntityDescription(
        key="started",
        translation_key="started",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: data.started,
    ),
    SoundSensorEntityDescription(
        key="dlna",
        translation_key="dlna",
        device_class=SensorDeviceClass.ENUM,
        options=DLNA_STATES,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda data: data.dlna if data.dlna in DLNA_STATES else None,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SoundConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the sensors of a SOUND server."""
    coordinator = entry.runtime_data
    has_key = coordinator.key_scope != SCOPE_NONE
    async_add_entities(
        SoundSensor(coordinator, description)
        for description in SENSORS
        if has_key or not description.needs_key
    )


class SoundSensor(SoundEntity, SensorEntity):
    """A sensor of a SOUND server."""

    entity_description: SoundSensorEntityDescription

    @property
    @override
    def native_value(self) -> StateType | datetime:
        """Return the value."""
        return self.entity_description.value_fn(self.coordinator.data)
