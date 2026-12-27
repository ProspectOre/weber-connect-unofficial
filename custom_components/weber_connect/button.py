"""Buttons that clear probe targets, run timers and control a grill."""

from __future__ import annotations

from collections.abc import Awaitable, Iterable

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .control_entity import (
    WeberControlEntity,
    WeberProbeControl,
    WeberSlotControl,
    async_add_probe_controls,
    async_add_when_reported,
    controllable_burners,
)
from .cook_commands import TIMER_COUNT
from .coordinator import WeberCoordinator
from .models import WeberRuntimeData
from .options import ControlAccess

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the buttons that the user's choice allows and the device supports."""

    runtime: WeberRuntimeData = entry.runtime_data
    coordinator = runtime.coordinator
    if coordinator.options.control_access is ControlAccess.READ_ONLY:
        return
    controls = coordinator.cloud_session.controls
    if coordinator.options.control_access is ControlAccess.GRILL:

        def grill_buttons() -> Iterable[type[WeberGrillButton]]:
            if controls.reported.light:
                yield WeberToggleLightButton
            if controls.reported.shutdown:
                yield WeberConfirmShutdownButton
            if controls.grill_limits() is not None:
                yield WeberConfirmGrillTemperatureButton
            if controllable_burners(coordinator):
                yield WeberConfirmBurnerButton

        async_add_when_reported(
            entry,
            coordinator,
            async_add_entities,
            grill_buttons,
            lambda button: (button(coordinator, entry),),
        )
    async_add_entities(
        button(coordinator, entry, number)
        for number in range(1, TIMER_COUNT + 1)
        for button in (WeberStartTimerButton, WeberCancelTimerButton)
    )

    def probe_controls(number: int) -> Iterable[WeberControlEntity]:
        yield WeberClearTargetButton(coordinator, entry, number)

    async_add_probe_controls(hass, entry, coordinator, async_add_entities, probe_controls)


class WeberClearTargetButton(WeberProbeControl, ButtonEntity):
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
        minutes = (await self.coordinator.timer_lengths.async_load())[self._slot]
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


class WeberGrillButton(WeberControlEntity, ButtonEntity):
    """A button for a control that only a grill has."""

    _attr_translation_key: str

    def __init__(self, coordinator: WeberCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, self._attr_translation_key)


class WeberToggleLightButton(WeberGrillButton):
    """Switch the knob lights over."""

    _attr_translation_key = "toggle_light"
    _attr_icon = "mdi:lightbulb-outline"

    @property
    def available(self) -> bool:
        return super().available and self._controls.reported.light

    async def async_press(self) -> None:
        await self._async_control(self._controls.async_toggle_light())


class WeberConfirmButton(WeberGrillButton):
    """Send the change that was chosen a moment ago."""

    async def _async_confirm(self, change: Awaitable[None]) -> None:
        # Start before refreshing so the entities show whether the choice was used.
        sending = self.hass.async_create_task(self._async_control(change), eager_start=True)
        self.coordinator.async_update_listeners()
        await sending


class WeberConfirmGrillTemperatureButton(WeberConfirmButton):
    """Send the grill temperature that was chosen a moment ago."""

    _attr_translation_key = "confirm_grill_target"
    _attr_icon = "mdi:grill"

    @property
    def available(self) -> bool:
        return super().available and self._controls.grill_limits() is not None

    async def async_press(self) -> None:
        await self._async_confirm(self._controls.async_confirm_grill_temperature())


class WeberConfirmBurnerButton(WeberConfirmButton):
    """Send the burner level that was chosen a moment ago."""

    _attr_translation_key = "confirm_burner"
    _attr_icon = "mdi:fire-alert"

    @property
    def available(self) -> bool:
        return super().available and bool(controllable_burners(self.coordinator))

    async def async_press(self) -> None:
        await self._async_confirm(self._controls.async_confirm_burner_level())


class WeberConfirmShutdownButton(WeberConfirmButton):
    """Shut the grill down, if that was prepared a moment ago."""

    _attr_translation_key = "confirm_shutdown"
    _attr_icon = "mdi:power"

    @property
    def available(self) -> bool:
        return super().available and self._controls.reported.shutdown

    async def async_press(self) -> None:
        await self._async_confirm(self._controls.async_shut_down())
