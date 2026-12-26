"""Local timer lengths shared by the length and start controls."""

from __future__ import annotations

import asyncio
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import restore_state
from homeassistant.helpers.storage import Store

from .const import DOMAIN
from .cook_commands import MAX_TIMER_MINUTES, MIN_TIMER_MINUTES, TIMER_COUNT

DEFAULT_TIMER_MINUTES = 5


class TimerLengths:
    """Keep each entry's choices even when its number entities are disabled."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.store = Store[list[int]](
            hass, 1, f"{DOMAIN}.timers.{entry.entry_id}", atomic_writes=True
        )
        self._hass = hass
        self._identity = entry.unique_id or entry.entry_id
        self.minutes = [DEFAULT_TIMER_MINUTES] * TIMER_COUNT
        self._loaded = False
        self._lock = asyncio.Lock()

    def _legacy_value(self, number: int) -> object:
        """Read the previous RestoreNumber data by registry ID, including renamed entities."""

        entity_id = er.async_get(self._hass).async_get_entity_id(
            "number", DOMAIN, f"{self._identity}_timer_{number}_duration"
        )
        if entity_id is None:
            return None
        saved: Any = restore_state.async_get(self._hass)
        # Home Assistant 2026.11 replaced the last_states index with this lookup.
        if hasattr(saved, "async_get_stored_state"):
            old = saved.async_get_stored_state(entity_id)
        else:
            old = saved.last_states.get(entity_id)
        return old.extra_data.as_dict().get("native_value") if old and old.extra_data else None

    async def async_load(self) -> list[int]:
        """Migrate once, before the number platform can skip disabled lengths."""

        async with self._lock:
            if not self._loaded:
                saved = await self.store.async_load()
                for slot in range(TIMER_COUNT):
                    value = (
                        saved[slot] if saved and slot < len(saved) else self._legacy_value(slot + 1)
                    )
                    if (
                        isinstance(value, int | float)
                        and not isinstance(value, bool)
                        and MIN_TIMER_MINUTES <= value <= MAX_TIMER_MINUTES
                        and value.is_integer()
                    ):
                        self.minutes[slot] = int(value)
                if saved is None and any(m != DEFAULT_TIMER_MINUTES for m in self.minutes):
                    await self.store.async_save(self.minutes)
                self._loaded = True
            return self.minutes

    async def async_set(self, slot: int, minutes: int) -> None:
        """Serialize writes so one timer cannot overwrite another timer's change."""

        await self.async_load()
        async with self._lock:
            updated = self.minutes.copy()
            updated[slot] = minutes
            await self.store.async_save(updated)
            self.minutes = updated
