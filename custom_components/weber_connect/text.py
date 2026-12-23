"""The name the Hub shows and reports."""

from __future__ import annotations

from homeassistant.components.text import TextEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .control_entity import WeberControlEntity
from .coordinator import WeberCoordinator
from .models import WeberRuntimeData
from .products import controls_supported

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the Hub name setting."""

    if controls_supported(entry):
        runtime: WeberRuntimeData = entry.runtime_data
        async_add_entities([WeberHubName(runtime.coordinator, entry)])


class WeberHubName(WeberControlEntity, TextEntity):
    """The Hub's own name. The device name in Home Assistant is separate."""

    _attr_translation_key = "hub_name"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_native_min = 1
    # The longest name a Hub can report. A new one that is too long is refused.
    _attr_native_max = 255
    _attr_icon = "mdi:rename-outline"

    def __init__(self, coordinator: WeberCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "hub_name")

    @property
    def native_value(self) -> str | None:
        value: str | None = self.coordinator.data.get("display_name")
        return value

    async def async_set_value(self, value: str) -> None:
        await self._async_control(self._controls.async_set_display_name(value))
