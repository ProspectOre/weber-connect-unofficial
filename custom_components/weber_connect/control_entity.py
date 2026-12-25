"""Shared behavior of the entities that change something on the Hub."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import CONTROL_PLATFORMS, DOMAIN
from .cook_controls import BROILERS, MAIN_BURNERS, CookControlError, CookControls
from .coordinator import WeberCoordinator
from .entity import WeberEntity, known_probe_numbers
from .options import ControlAccess, WeberOptions

# How the unique IDs of the controls that only a grill has end.
GRILL_CONTROLS = (
    "_toggle_light",
    "_prepare_shutdown",
    "_confirm_shutdown",
    "_set_grill_target",
    "_confirm_grill_target",
)


class WeberControlEntity(WeberEntity):
    """An entity that changes something on the Hub."""

    @property
    def _controls(self) -> CookControls:
        return self.coordinator.cloud_session.controls

    @property
    def available(self) -> bool:
        return super().available and bool(self.coordinator.data.get("connected"))

    async def _async_control(self, change: Awaitable[None]) -> None:
        """Show a refused or unconfirmed change to whoever asked for it."""

        try:
            await change
        except CookControlError as exc:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key=exc.reason,
                translation_placeholders=exc.placeholders,
            ) from exc


class WeberSlotControl(WeberControlEntity):
    """A control for one numbered probe or timer."""

    def __init__(
        self, coordinator: WeberCoordinator, entry: ConfigEntry, key: str, number: int
    ) -> None:
        super().__init__(coordinator, entry, key)
        self._number = number
        self._slot = number - 1
        self._attr_translation_placeholders = {"number": str(number)}


class WeberProbeControl(WeberSlotControl):
    """A control for one probe, named after the food if the user gave it a nickname."""

    _attr_translation_key: str

    def __init__(
        self, coordinator: WeberCoordinator, entry: ConfigEntry, key: str, number: int
    ) -> None:
        super().__init__(coordinator, entry, key, number)
        if nickname := coordinator.options.probe_name(number):
            self._attr_translation_key = f"{self._attr_translation_key}_named"
            self._attr_translation_placeholders = {"nickname": nickname, "number": str(number)}


def _is_allowed(unique_id: str, options: WeberOptions) -> bool:
    if "burner" in unique_id:
        return options.burner_override
    if unique_id.endswith(GRILL_CONTROLS):
        return options.control_access is ControlAccess.GRILL
    return options.control_access is not ControlAccess.READ_ONLY


def async_remove_disallowed_controls(
    hass: HomeAssistant, entry: ConfigEntry, options: WeberOptions
) -> None:
    """Remove the controls that the user has switched off, and one that was replaced."""

    registry = er.async_get(hass)
    for item in er.async_entries_for_config_entry(registry, entry.entry_id):
        # Preparing a shutdown was a button until 3.4.0b2. It is a switch now.
        replaced = item.domain == "button" and item.unique_id.endswith("_prepare_shutdown")
        if item.domain in CONTROL_PLATFORMS and (
            replaced or not _is_allowed(item.unique_id, options)
        ):
            registry.async_remove(item.entity_id)


def controllable_burners(coordinator: WeberCoordinator) -> list[int]:
    """Return the burners that can be changed, or none if the grill has a kind that can't.

    All levels are sent together, so one burner of an unfamiliar kind rules out the rest.
    """

    if not coordinator.cloud_session.controls.burners_supported:
        return []
    kinds = {
        number: coordinator.data[f"burner_{number}_type"]
        for number in coordinator.data["reported_burner_numbers"]
    }
    if not set(kinds.values()) <= MAIN_BURNERS | BROILERS:
        return []
    return [number for number, kind in kinds.items() if kind in MAIN_BURNERS]


def async_add_when_reported[Key](
    entry: ConfigEntry,
    coordinator: WeberCoordinator,
    async_add_entities: AddConfigEntryEntitiesCallback,
    reported: Callable[[], Iterable[Key]],
    create: Callable[[Key], Iterable[WeberControlEntity]],
) -> None:
    """Add the controls a device supports, once it has said so."""

    added: set[Key] = set()

    def add_new() -> None:
        new = [key for key in reported() if key not in added]
        if new:
            added.update(new)
            async_add_entities(control for key in new for control in create(key))

    add_new()
    entry.async_on_unload(coordinator.async_add_listener(add_new))


def async_add_probe_controls(
    hass: HomeAssistant,
    entry: ConfigEntry,
    coordinator: WeberCoordinator,
    async_add_entities: AddConfigEntryEntitiesCallback,
    create: Callable[[int], Iterable[WeberControlEntity]],
) -> None:
    """Add controls for known probes now, and for others when they are reported."""

    known = known_probe_numbers(hass, entry)
    async_add_when_reported(
        entry,
        coordinator,
        async_add_entities,
        lambda: sorted(known | set(coordinator.data.get("reported_probe_numbers", ()))),
        create,
    )
