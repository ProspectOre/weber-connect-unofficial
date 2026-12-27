"""The first of the two steps that shut a grill down."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.event import async_call_later

from .control_entity import WeberControlEntity, async_add_when_reported
from .cook_controls import PREPARED_WINDOW
from .coordinator import WeberCoordinator
from .models import WeberRuntimeData
from .options import ControlAccess

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the shutdown switch if the user allows it and the grill supports it."""

    runtime: WeberRuntimeData = entry.runtime_data
    coordinator = runtime.coordinator
    if coordinator.options.control_access is not ControlAccess.GRILL:
        return
    controls = coordinator.cloud_session.controls

    def shutdown_switch() -> Iterable[type[WeberPrepareShutdownSwitch]]:
        if controls.reported.shutdown:
            yield WeberPrepareShutdownSwitch

    async_add_when_reported(
        entry,
        coordinator,
        async_add_entities,
        shutdown_switch,
        lambda switch: (switch(coordinator, entry),),
    )


class WeberPrepareShutdownSwitch(WeberControlEntity, SwitchEntity):
    """On while a shutdown can be confirmed. Switching it sends nothing."""

    _attr_translation_key = "prepare_shutdown"
    _attr_icon = "mdi:power-settings"

    def __init__(self, coordinator: WeberCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "prepare_shutdown")
        self._cancel_expiry: CALLBACK_TYPE | None = None

    @property
    def available(self) -> bool:
        return super().available and self._controls.reported.shutdown

    @property
    def is_on(self) -> bool:
        return self._controls.shutdown_prepared

    async def async_turn_on(self, **kwargs: Any) -> None:
        self._controls.prepare_shutdown()
        self._stop_expiry()
        self._cancel_expiry = async_call_later(self.hass, PREPARED_WINDOW, self._async_expired)
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        self._controls.discard_shutdown()
        self._stop_expiry()
        self.async_write_ha_state()

    async def async_will_remove_from_hass(self) -> None:
        self._stop_expiry()
        await super().async_will_remove_from_hass()

    @callback
    def _async_expired(self, _now: datetime) -> None:
        """Show that the time to confirm is over without waiting for a report."""

        self._cancel_expiry = None
        self.async_write_ha_state()

    def _stop_expiry(self) -> None:
        if self._cancel_expiry is not None:
            self._cancel_expiry()
            self._cancel_expiry = None
