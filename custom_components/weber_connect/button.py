"""Buttons that clear probe targets, run timers and shut down a cleared grill."""

from __future__ import annotations

from collections.abc import Iterable

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .control_entity import (
    WeberControlEntity,
    WeberSlotControl,
    async_add_probe_controls,
)
from .cook_commands import TIMER_COUNT
from .coordinator import WeberCoordinator
from .models import WeberRuntimeData
from .products import controls_supported, shutdown_supported

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up timer buttons, and a clear button for every known probe."""

    runtime: WeberRuntimeData = entry.runtime_data
    coordinator = runtime.coordinator
    if shutdown_supported(entry):
        async_add_entities(
            [
                WeberPrepareShutdownButton(coordinator, entry),
                WeberConfirmShutdownButton(coordinator, entry),
            ]
        )
    if not controls_supported(entry):
        return
    async_add_entities(
        button(coordinator, entry, number)
        for number in range(1, TIMER_COUNT + 1)
        for button in (WeberStartTimerButton, WeberCancelTimerButton)
    )

    def probe_controls(number: int) -> Iterable[WeberControlEntity]:
        yield WeberClearTargetButton(coordinator, entry, number)

    async_add_probe_controls(hass, entry, coordinator, async_add_entities, probe_controls)


class WeberClearTargetButton(WeberSlotControl, ButtonEntity):
    """Remove one probe's target."""

    _attr_translation_key = "clear_probe_target"
    _attr_icon = "mdi:thermometer-off"

    def __init__(self, coordinator: WeberCoordinator, entry: ConfigEntry, number: int) -> None:
        super().__init__(coordinator, entry, f"probe_{number}_clear_target", number)

    async def async_press(self) -> None:
        await self._async_control(self._controls.async_clear_probe_target(self._slot))


class WeberStartTimerButton(WeberSlotControl, ButtonEntity):
    """Start one timer for the length set in Home Assistant."""

    _attr_translation_key = "start_timer"
    _attr_icon = "mdi:timer-play-outline"

    def __init__(self, coordinator: WeberCoordinator, entry: ConfigEntry, number: int) -> None:
        super().__init__(coordinator, entry, f"timer_{number}_start", number)
        self._attr_entity_registry_enabled_default = number == 1

    async def async_press(self) -> None:
        minutes = self.coordinator.timer_minutes[self._slot]
        await self._async_control(self._controls.async_start_timer(self._slot, minutes))


class WeberCancelTimerButton(WeberSlotControl, ButtonEntity):
    """Cancel one timer."""

    _attr_translation_key = "cancel_timer"
    _attr_icon = "mdi:timer-off-outline"

    def __init__(self, coordinator: WeberCoordinator, entry: ConfigEntry, number: int) -> None:
        super().__init__(coordinator, entry, f"timer_{number}_cancel", number)
        self._attr_entity_registry_enabled_default = number == 1

    async def async_press(self) -> None:
        await self._async_control(self._controls.async_cancel_timer(self._slot))


class WeberPrepareShutdownButton(WeberControlEntity, ButtonEntity):
    """Allow one shutdown for a short time. This sends nothing."""

    _attr_translation_key = "prepare_shutdown"
    _attr_icon = "mdi:power-settings"

    def __init__(self, coordinator: WeberCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "prepare_shutdown")

    async def async_press(self) -> None:
        self._controls.prepare_shutdown()


class WeberConfirmShutdownButton(WeberControlEntity, ButtonEntity):
    """Shut the grill down, if that was prepared a moment ago."""

    _attr_translation_key = "confirm_shutdown"
    _attr_icon = "mdi:power"

    def __init__(self, coordinator: WeberCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "confirm_shutdown")

    async def async_press(self) -> None:
        await self._async_control(self._controls.async_shut_down())
