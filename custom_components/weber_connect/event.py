"""Alerts from a Weber device as a Home Assistant event."""

from __future__ import annotations

from homeassistant.components.event import EventEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .alerts import ALERT_TYPES, Alert
from .coordinator import WeberCoordinator
from .entity import WeberEntity
from .models import WeberRuntimeData


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the alert event."""

    runtime: WeberRuntimeData = entry.runtime_data
    async_add_entities([WeberAlertEvent(runtime.coordinator, entry)])


class WeberAlertEvent(WeberEntity, EventEntity):
    """Fire when the device reports something that needs attention."""

    _attr_translation_key = "alert"
    _attr_icon = "mdi:bell-outline"
    _attr_event_types = ALERT_TYPES

    def __init__(self, coordinator: WeberCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "alert")

    async def async_added_to_hass(self) -> None:
        """Receive alerts while the entity exists."""

        await super().async_added_to_hass()
        self.coordinator.cloud_session.alert_callback = self._async_alert

    async def async_will_remove_from_hass(self) -> None:
        """Stop receiving alerts."""

        self.coordinator.cloud_session.alert_callback = None
        await super().async_will_remove_from_hass()

    @callback
    def _async_alert(self, alert: Alert) -> None:
        self._trigger_event(alert.event_type, alert.details)
        self.async_write_ha_state()
