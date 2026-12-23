"""Shared behavior of the entities that change something on the Hub."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DOMAIN
from .cook_controls import CookControlError, CookControls
from .coordinator import WeberCoordinator
from .entity import CONNECT_HUB, WeberEntity, controller_model, known_probe_numbers

# Add a model here once its owner has confirmed the controls on the real product.
CONTROL_MODELS = frozenset({CONNECT_HUB})


def controls_supported(entry: ConfigEntry) -> bool:
    """Whether this product's controls have been cleared for use."""

    return controller_model(entry) in CONTROL_MODELS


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


def async_add_probe_controls(
    hass: HomeAssistant,
    entry: ConfigEntry,
    coordinator: WeberCoordinator,
    async_add_entities: AddConfigEntryEntitiesCallback,
    create: Callable[[int], Iterable[WeberControlEntity]],
) -> None:
    """Add controls for known probes now, and for others when they are reported."""

    known = known_probe_numbers(hass, entry)
    added: set[int] = set()

    def add_new_probes() -> None:
        numbers = known | set(coordinator.data.get("reported_probe_numbers", ()))
        new = sorted(numbers - added)
        if new:
            added.update(new)
            async_add_entities(control for number in new for control in create(number))

    add_new_probes()
    entry.async_on_unload(coordinator.async_add_listener(add_new_probes))
