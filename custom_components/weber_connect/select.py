"""What the device's own display shows, and in which unit."""

from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .control_entity import WeberControlEntity, async_add_when_reported
from .coordinator import WeberCoordinator
from .models import WeberRuntimeData
from .options import ControlAccess
from .saber_frames import DISPLAY_CONTENT, TEMPERATURE_UNITS

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the display settings."""

    runtime: WeberRuntimeData = entry.runtime_data
    coordinator = runtime.coordinator
    if coordinator.options.control_access is ControlAccess.READ_ONLY:
        return
    async_add_entities([WeberTemperatureUnit(coordinator, entry)])
    controls = coordinator.cloud_session.controls
    async_add_when_reported(
        entry,
        coordinator,
        async_add_entities,
        lambda: (WeberDisplayContent,) if controls.reported.display_content else (),
        lambda select: (select(coordinator, entry),),
    )


class WeberDisplayContent(WeberControlEntity, SelectEntity):
    """What the device's display shows."""

    _attr_translation_key = "display_content"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:monitor-dashboard"

    def __init__(self, coordinator: WeberCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "display_content")
        self._attr_options = list(DISPLAY_CONTENT.values())

    @property
    def available(self) -> bool:
        """A device can stop reporting this control, for example after an update."""

        return super().available and self._controls.reported.display_content

    @property
    def current_option(self) -> str | None:
        value: str | None = self.coordinator.data.get("display_content")
        return value if value in self.options else None

    async def async_select_option(self, option: str) -> None:
        await self._async_control(self._controls.async_set_display_content(option))


class WeberTemperatureUnit(WeberControlEntity, SelectEntity):
    """The unit the device displays. Home Assistant keeps its own unit."""

    _attr_translation_key = "temperature_unit"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:temperature-celsius"

    def __init__(self, coordinator: WeberCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "temperature_unit")
        self._attr_options = list(TEMPERATURE_UNITS.values())

    @property
    def current_option(self) -> str | None:
        value: str | None = self.coordinator.data.get("temperature_unit")
        return value if value in self.options else None

    async def async_select_option(self, option: str) -> None:
        await self._async_control(self._controls.async_set_temperature_unit(option))
