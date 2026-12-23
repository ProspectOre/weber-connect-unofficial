"""The temperature unit on the Hub's own display."""

from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .control_entity import WeberControlEntity
from .coordinator import WeberCoordinator
from .models import WeberRuntimeData
from .products import controls_supported
from .saber_frames import TEMPERATURE_UNITS

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the temperature unit setting."""

    if controls_supported(entry):
        runtime: WeberRuntimeData = entry.runtime_data
        async_add_entities([WeberTemperatureUnit(runtime.coordinator, entry)])


class WeberTemperatureUnit(WeberControlEntity, SelectEntity):
    """The unit the Hub displays. Home Assistant keeps its own unit."""

    _attr_translation_key = "temperature_unit"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:temperature-celsius"

    def __init__(self, coordinator: WeberCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "temperature_unit")
        self._attr_options = list(TEMPERATURE_UNITS.values())

    @property
    def current_option(self) -> str | None:
        value: str | None = self.coordinator.data.get("temperature_unit")
        return value

    async def async_select_option(self, option: str) -> None:
        await self._async_control(self._controls.async_set_temperature_unit(option))
