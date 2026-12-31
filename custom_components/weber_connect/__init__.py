"""Unofficial native Home Assistant integration for Weber Connect."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType

from .const import CONF_PAIRING_KEY_REF, DOMAIN, PLATFORMS
from .control_entity import async_remove_disallowed_controls
from .coordinator import WeberCoordinator
from .issues import async_clean_up_saved_issues
from .models import WeberRuntimeData
from .pairing_storage import PairingKeyStore
from .timer_lengths import TimerLengths

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, _config: ConfigType) -> bool:
    """Clear Repairs that earlier versions saved, before any hub loads."""

    async_clean_up_saved_issues(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up a Weber hub from a config entry."""

    coordinator = WeberCoordinator(hass, entry)
    # A sleeping grill or a busy Bluetooth proxy must never delay Home
    # Assistant startup. Publish a complete, honest initial state immediately;
    # the entry-scoped background loop performs the first transport read after
    # the entity platforms are ready.
    coordinator.async_set_updated_data(coordinator.initial_state())
    entry.runtime_data = WeberRuntimeData(coordinator=coordinator)
    await coordinator.timer_lengths.async_load()
    async_remove_disallowed_controls(hass, entry, coordinator.options)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    coordinator.async_start()
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a Weber hub and close its cloud connection."""

    runtime: WeberRuntimeData = entry.runtime_data
    # Unloading can yield or fail. Never leave the old session authorized.
    runtime.coordinator.cloud_session.controls.revoke()
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await runtime.coordinator.async_close()
    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove saved lengths and pairing keys when deleting an entry."""

    await TimerLengths(hass, entry).store.async_remove()

    reference = entry.data.get(CONF_PAIRING_KEY_REF)
    if reference is not None:
        await PairingKeyStore(hass, reference).async_remove()
