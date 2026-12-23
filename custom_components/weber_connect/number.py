"""Settable probe targets and timer lengths for Weber Connect."""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING

from homeassistant.components.number import NumberEntity, NumberMode, RestoreNumber
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfTemperature, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .control_entity import (
    WeberControlEntity,
    WeberSlotControl,
    async_add_probe_controls,
)
from .cook_commands import MAX_TIMER_MINUTES, MIN_TIMER_MINUTES, TIMER_COUNT
from .coordinator import WeberCoordinator
from .models import WeberRuntimeData
from .products import controls_supported

if TYPE_CHECKING:
    from homeassistant.components.number.const import NumberDeviceClass
else:
    from homeassistant.components.number import NumberDeviceClass

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up timer lengths, and a target for every known probe."""

    if not controls_supported(entry):
        return
    runtime: WeberRuntimeData = entry.runtime_data
    coordinator = runtime.coordinator
    async_add_entities(
        WeberTimerDuration(coordinator, entry, number) for number in range(1, TIMER_COUNT + 1)
    )

    def probe_controls(number: int) -> Iterable[WeberControlEntity]:
        yield WeberProbeTarget(coordinator, entry, number)

    async_add_probe_controls(hass, entry, coordinator, async_add_entities, probe_controls)


class WeberProbeTarget(WeberSlotControl, NumberEntity):
    """The temperature at which the Hub alerts for one probe."""

    _attr_translation_key = "probe_target"
    _attr_device_class = NumberDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_native_step = 0.1
    _attr_mode = NumberMode.BOX
    _attr_icon = "mdi:thermometer-check"

    def __init__(self, coordinator: WeberCoordinator, entry: ConfigEntry, number: int) -> None:
        super().__init__(coordinator, entry, f"probe_{number}_set_target", number)

    @property
    def native_value(self) -> float | None:
        """Return only a target the Hub reports, never the last one requested."""

        value: float | None = self.coordinator.data.get(f"probe_{self._number}_target_temperature")
        return value

    @property
    def native_min_value(self) -> float:
        return self._controls.limits(self._slot).minimum_dc / 10

    @property
    def native_max_value(self) -> float:
        return self._controls.limits(self._slot).maximum_dc / 10

    async def async_set_native_value(self, value: float) -> None:
        await self._async_control(self._controls.async_set_probe_target(self._slot, value))


class WeberTimerDuration(WeberSlotControl, RestoreNumber):
    """How long a timer runs when its start button is pressed."""

    _attr_translation_key = "timer_duration"
    _attr_device_class = NumberDeviceClass.DURATION
    _attr_native_unit_of_measurement = UnitOfTime.MINUTES
    _attr_native_min_value = MIN_TIMER_MINUTES
    _attr_native_max_value = MAX_TIMER_MINUTES
    _attr_native_step = 1
    _attr_mode = NumberMode.BOX
    _attr_icon = "mdi:timer-cog-outline"

    def __init__(self, coordinator: WeberCoordinator, entry: ConfigEntry, number: int) -> None:
        super().__init__(coordinator, entry, f"timer_{number}_duration", number)
        self._attr_entity_registry_enabled_default = number == 1

    @property
    def available(self) -> bool:
        """This length is kept in Home Assistant, so it never depends on the Hub."""

        return True

    @property
    def native_value(self) -> int:
        return self.coordinator.timer_minutes[self._slot]

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        restored = await self.async_get_last_number_data()
        value = restored.native_value if restored is not None else None
        if value is not None and MIN_TIMER_MINUTES <= value <= MAX_TIMER_MINUTES:
            self.coordinator.timer_minutes[self._slot] = int(value)

    async def async_set_native_value(self, value: float) -> None:
        self.coordinator.timer_minutes[self._slot] = int(value)
        self.async_write_ha_state()
