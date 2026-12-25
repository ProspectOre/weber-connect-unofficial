"""The name the device shows and reports."""

from __future__ import annotations

from homeassistant.components.text import TextEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .control_entity import WeberControlEntity
from .coordinator import WeberCoordinator
from .models import WeberRuntimeData
from .options import ControlAccess

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the name setting."""

    runtime: WeberRuntimeData = entry.runtime_data
    if runtime.coordinator.options.control_access is not ControlAccess.READ_ONLY:
        async_add_entities([WeberDisplayName(runtime.coordinator, entry)])


class WeberDisplayName(WeberControlEntity, TextEntity):
    """The device's own name. The device name in Home Assistant is separate."""

    _attr_translation_key = "display_name"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_native_min = 1
    # The longest name a device can report. A new one that is too long is refused.
    _attr_native_max = 255
    _attr_icon = "mdi:rename-outline"

    def __init__(self, coordinator: WeberCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "display_name")

    @property
    def native_value(self) -> str | None:
        value: str | None = self.coordinator.data.get("display_name")
        return value

    async def async_set_value(self, value: str) -> None:
        await self._async_control(self._controls.async_set_display_name(value))
