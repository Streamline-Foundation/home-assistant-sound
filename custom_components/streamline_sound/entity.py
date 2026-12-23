"""Base entity for the Streamline SOUND integration."""

from typing import override

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import EntityDescription
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import SoundCoordinator


class SoundEntity(CoordinatorEntity[SoundCoordinator]):
    """An entity of one SOUND server."""

    _attr_has_entity_name = True
    # Every entity but Online needs the server to be reachable.
    _needs_server = True

    def __init__(self, coordinator: SoundCoordinator, description: EntityDescription) -> None:
        """Initialize the entity."""
        super().__init__(coordinator)
        entry_id = coordinator.config_entry.entry_id
        self.entity_description = description
        self._attr_unique_id = f"{entry_id}_{description.key}"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry_id)})

    @property
    @override
    def available(self) -> bool:
        """Return whether the entity has something to report."""
        if not super().available:
            return False
        return self.coordinator.data.online or not self._needs_server
