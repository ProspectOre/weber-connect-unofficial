"""Settable temperatures, timer lengths and burner levels for Weber Connect."""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

from homeassistant.components.number import NumberEntity, NumberMode, RestoreNumber
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfTemperature, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .capabilities import TemperatureLimits
from .const import DOMAIN
from .control_entity import (
    WeberControlEntity,
    WeberSlotControl,
    async_add_probe_controls,
    async_add_when_reported,
)
from .cook_commands import (
    MAX_BURNER_LEVEL,
    MAX_GRILL_DC,
    MAX_TIMER_MINUTES,
    MIN_GRILL_DC,
    MIN_TIMER_MINUTES,
    TIMER_COUNT,
)
from .cook_controls import MAIN_BURNER_TYPES
from .coordinator import WeberCoordinator
from .models import WeberRuntimeData
from .options import ControlAccess
from .saber_frames import BURNER_TYPES

if TYPE_CHECKING:
    from homeassistant.components.number.const import NumberDeviceClass
else:
    from homeassistant.components.number import NumberDeviceClass

PARALLEL_UPDATES = 0
MAIN_BURNERS = frozenset(BURNER_TYPES[value] for value in MAIN_BURNER_TYPES)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the numbers that the user's choice allows and the device supports."""

    runtime: WeberRuntimeData = entry.runtime_data
    coordinator = runtime.coordinator
    controls = coordinator.cloud_session.controls
    if coordinator.options.control_access is ControlAccess.READ_ONLY:
        return
    if coordinator.options.control_access is ControlAccess.GRILL:

        def grill_numbers() -> Iterable[int]:
            # Zero stands for the grill itself, and the rest for its main burners.
            if controls.grill_limits() is not None:
                yield 0
            if controls.burners_supported:
                yield from (
                    number
                    for number in coordinator.data["reported_burner_numbers"]
                    if coordinator.data[f"burner_{number}_type"] in MAIN_BURNERS
                )

        async_add_when_reported(
            entry,
            coordinator,
            async_add_entities,
            grill_numbers,
            lambda number: (
                WeberBurnerLevel(coordinator, entry, number)
                if number
                else WeberGrillTemperature(coordinator, entry),
            ),
        )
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


class WeberGrillTemperature(WeberControlEntity, NumberEntity):
    """The target of a grill that is already cooking."""

    _attr_translation_key = "grill_target"
    _attr_device_class = NumberDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_mode = NumberMode.BOX
    _attr_icon = "mdi:grill"

    def __init__(self, coordinator: WeberCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "set_grill_target")
        # Reported limits were needed to get here, and a later report may change them.
        self._limits = self._controls.grill_limits() or TemperatureLimits(
            MIN_GRILL_DC, MAX_GRILL_DC
        )

    @property
    def native_value(self) -> float | None:
        """Return only a target the grill reports, never the last one requested."""

        value: float | None = self.coordinator.data.get("target_grill_temperature")
        return value

    @property
    def native_min_value(self) -> float:
        return (self._controls.grill_limits() or self._limits).minimum_dc / 10

    @property
    def native_max_value(self) -> float:
        return (self._controls.grill_limits() or self._limits).maximum_dc / 10

    async def async_set_native_value(self, value: float) -> None:
        await self._async_control(self._controls.async_set_grill_temperature(value))


class WeberBurnerLevel(WeberSlotControl, NumberEntity):
    """The level of one burner. Choosing one sends nothing until it is confirmed."""

    _attr_translation_key = "burner_level"
    _attr_native_min_value = 0
    _attr_native_max_value = MAX_BURNER_LEVEL
    _attr_native_step = 1
    _attr_mode = NumberMode.BOX
    _attr_icon = "mdi:gas-burner"

    def __init__(self, coordinator: WeberCoordinator, entry: ConfigEntry, number: int) -> None:
        super().__init__(coordinator, entry, f"burner_{number}_set_level", number)

    @property
    def native_value(self) -> int | None:
        """Return only what the grill reports, with zero for a burner that is off."""

        state = self.coordinator.data.get(f"burner_{self._number}_state")
        if state == "off":
            return 0
        level: int | None = self.coordinator.data.get(f"burner_{self._number}_target_intensity")
        return level if state == "on" else None

    async def async_set_native_value(self, value: float) -> None:
        if not value.is_integer():
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="burner_level_not_whole"
            )
        self._controls.prepare_burner_level(self._slot, int(value))
        # Choosing one burner drops the choice made for another.
        self.coordinator.async_update_listeners()

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Show what the confirm button would send."""

        level = self._controls.prepared_burner_level(self._slot)
        return {} if level is None else {"level_to_confirm": level}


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
