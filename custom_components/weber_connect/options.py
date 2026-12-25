"""Typed user options for Weber Connect Unofficial."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Mapping

from .const import (
    CONF_BURNER_OVERRIDE,
    CONF_CONNECTION,
    CONF_CONNECTION_MODE,
    CONF_CONTROL_ACCESS,
    CONF_CONTROLS,
    CONF_PROBE_NAME_PREFIX,
    CONF_PROBES,
    MAX_PROBE_SLOTS,
)


class ConnectionMode(StrEnum):
    """How Home Assistant should receive live Weber data."""

    PHONE_AND_HOME_ASSISTANT = "phone_and_home_assistant"


class ControlAccess(StrEnum):
    """What Home Assistant may change. Each level includes the one before it."""

    READ_ONLY = "read_only"
    CONTROLS = "controls"
    GRILL = "grill"


@dataclass(frozen=True, slots=True)
class WeberOptions:
    """Validated effective options with product defaults."""

    connection_mode: ConnectionMode = ConnectionMode.PHONE_AND_HOME_ASSISTANT
    probe_names: tuple[str, ...] = ("", "", "", "")
    control_access: ControlAccess = ControlAccess.READ_ONLY
    burner_override: bool = False

    @property
    def cloud_enabled(self) -> bool:
        """Whether online reads are enabled for phone + Home Assistant use."""

        return self.connection_mode is ConnectionMode.PHONE_AND_HOME_ASSISTANT

    def probe_name(self, number: int) -> str:
        """Return a cleaned optional nickname for one physical probe slot."""

        if not 1 <= number <= MAX_PROBE_SLOTS:
            raise ValueError(f"Probe number must be between 1 and {MAX_PROBE_SLOTS}.")
        return self.probe_names[number - 1] if number <= len(self.probe_names) else ""

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> WeberOptions:
        """Build effective options from Home Assistant's stored mapping."""

        connection = _mapping(raw.get(CONF_CONNECTION))
        probes = _mapping(raw.get(CONF_PROBES))
        try:
            mode = ConnectionMode(
                connection.get(
                    CONF_CONNECTION_MODE,
                    ConnectionMode.PHONE_AND_HOME_ASSISTANT,
                )
            )
        except ValueError:
            # Versions through 3.1.2 offered an unauthenticated local telemetry
            # mode. Fail closed by migrating that retired value to cloud reads.
            mode = ConnectionMode.PHONE_AND_HOME_ASSISTANT

        controls = _mapping(raw.get(CONF_CONTROLS))
        try:
            access = ControlAccess(str(controls.get(CONF_CONTROL_ACCESS)))
        except ValueError:
            # Missing after an upgrade, or unreadable. Never grant what was not chosen.
            access = ControlAccess.READ_ONLY

        names = tuple(_probe_name(probes, number) for number in range(1, MAX_PROBE_SLOTS + 1))
        last_named = max((index + 1 for index, name in enumerate(names) if name), default=4)
        names = names[: max(4, last_named)]
        return cls(
            connection_mode=mode,
            probe_names=names,
            control_access=access,
            burner_override=(
                access is ControlAccess.GRILL and controls.get(CONF_BURNER_OVERRIDE) is True
            ),
        )

    def as_dict(self) -> dict[str, Any]:
        """Serialize options into native Home Assistant form sections."""

        return {
            CONF_CONNECTION: {
                CONF_CONNECTION_MODE: self.connection_mode.value,
            },
            CONF_PROBES: {
                f"{CONF_PROBE_NAME_PREFIX}{number}": self.probe_name(number)
                for number in range(1, len(self.probe_names) + 1)
            },
            CONF_CONTROLS: {
                CONF_CONTROL_ACCESS: self.control_access.value,
                CONF_BURNER_OVERRIDE: self.burner_override,
            },
        }


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _probe_name(probes: Mapping[str, Any], number: int) -> str:
    return str(probes.get(f"{CONF_PROBE_NAME_PREFIX}{number}", "")).strip()[:40]
