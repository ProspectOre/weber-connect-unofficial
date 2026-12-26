"""Encode the only commands Home Assistant may send to a Weber controller.

Each command is a typed value whose bytes are built here, so no caller can send
a message type or payload of its own. Nothing in this module can light a grill,
change its mode, or touch a guided cook. Three commands affect heat: one ends a
cook, one changes the temperature of a grill that is already cooking, and one
changes the levels of burners. `CookControls.permits` decides when each may be sent.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass

from .const import MAX_PROBE_SLOTS
from .programs import PROBE_SESSION, SUPPORTED_PROGRAM_VERSIONS

SESSION_COMMAND = 0x01
TIMER_COMMAND = 0x02
PLAN_COMMAND = 0x04
SETTINGS_COMMAND = 0x09
COOK_MODE_COMMAND = 0x0C

TIMER_COUNT = 4
MIN_TIMER_MINUTES = 1
MAX_TIMER_MINUTES = 24 * 60
MAX_SIMPLE_PLAN_ID = 0xFF
# A ceiling for any food probe target, whatever limits a controller reports.
MIN_TARGET_DC = 0
MAX_TARGET_DC = 3000
# The same for a grill: 140 to 600 °F, rounded outward.
MIN_GRILL_DC = 600
MAX_GRILL_DC = 3160
MAX_NAME_BYTES = 248

# A target set by hand belongs to no cooking program, so its program ID is zero.
SIMPLE_PROGRAM_ID = bytes(16)
SIMPLE_PROGRAM_HEX = SIMPLE_PROGRAM_ID.hex()

_TIMER_START = 1
_TIMER_RESET = 2
_SESSION_START = 2
_SESSION_REMOVE = 4
_PLAN_TITLE = b"Primitive"
_PLAN_STEP = 2
_NO_CAVITY_TARGET = -32768
_PROBE_TEMPERATURE_ABOVE = 3
_ANY_TRIGGER = 2
_UNIT_SETTING = 6
_NAME_SETTING = 7
_DISPLAY_CONTENT_SETTING = 22
_LIGHT_SETTING = 23
_GRILL_MODE = 1
_MANUAL_MODE = 7
_BURNER_OFF = 1
_BURNER_ON = 2
# The first message version that can carry each kind of command.
COOK_MODE_VERSION = 7
DISPLAY_CONTENT_VERSION = 10
BURNER_VERSION = 11
MAX_BURNER_LEVEL = 10
MAX_BURNERS = 16


@dataclass(frozen=True, slots=True)
class StartTimer:
    """Start one countdown timer."""

    slot: int
    minutes: int


@dataclass(frozen=True, slots=True)
class ResetTimer:
    """Cancel one countdown timer."""

    slot: int


@dataclass(frozen=True, slots=True)
class SendProbeTarget:
    """Send a one-step plan that alerts when a probe reaches a temperature."""

    slot: int
    plan_id: int
    target_dc: int


@dataclass(frozen=True, slots=True)
class StartProbeTarget:
    """Start the plan last sent for a probe."""

    slot: int
    plan_id: int
    target_dc: int  # Checked again at start. Only the plan carries this on the wire.


@dataclass(frozen=True, slots=True)
class RemoveProbeTarget:
    """Remove a target that belongs to no cooking program."""

    slot: int
    plan_id: int


@dataclass(frozen=True, slots=True)
class SetDisplayName:
    """Change the name the controller shows and reports."""

    name: str


@dataclass(frozen=True, slots=True)
class SetTemperatureUnit:
    """Change the unit on the controller's own display."""

    fahrenheit: bool


@dataclass(frozen=True, slots=True)
class SetDisplayContent:
    """Change what the controller's own display shows."""

    content: int


@dataclass(frozen=True, slots=True)
class ToggleLight:
    """Switch the knob lights over. The controller never reports their state."""


@dataclass(frozen=True, slots=True)
class SetGrillTemperature:
    """Change the target of a grill that is already cooking in grill mode."""

    target_dc: int


@dataclass(frozen=True, slots=True)
class BurnerSetting:
    """What one burner should do, on the controller's own scale of 0 to 255."""

    index: int
    is_on: bool
    intensity: int
    locked: bool


@dataclass(frozen=True, slots=True)
class SetBurners:
    """Set the levels of every main burner of a grill in manual mode."""

    burners: tuple[BurnerSetting, ...]
    # The wire format carries the entire vector. Keep the choice for the final check.
    chosen_index: int
    chosen_level: int


@dataclass(frozen=True, slots=True)
class ShutDown:
    """End the cook and let the grill shut itself down."""


CookCommand = (
    StartTimer
    | ResetTimer
    | SendProbeTarget
    | StartProbeTarget
    | RemoveProbeTarget
    | SetDisplayName
    | SetTemperatureUnit
    | SetDisplayContent
    | ToggleLight
    | SetGrillTemperature
    | SetBurners
    | ShutDown
)


def _within(value: object, low: int, high: int) -> int:
    if type(value) is not int or not low <= value <= high:
        raise ValueError("The cook command is outside its supported range.")
    return value


def display_name_error(name: object) -> str | None:
    """Explain a refusal without changing the name the user supplied."""

    if type(name) is not str or not name:
        return "name_invalid"
    if name != name.strip() or not name.isprintable():
        return "name_invalid_characters"
    if len(name.encode("utf-8")) > MAX_NAME_BYTES:
        return "name_invalid"
    return None


def valid_display_name(name: object) -> bool:
    """Whether a controller can be given this name."""

    return display_name_error(name) is None


def burner_intensity(level: int) -> int:
    """Convert a burner level of 1 to 10 to the controller's own scale."""

    return (_within(level, 1, MAX_BURNER_LEVEL) - 1) * 255 // (MAX_BURNER_LEVEL - 1)


def _burner_payload(burner: BurnerSetting) -> bytes:
    if type(burner.is_on) is not bool or type(burner.locked) is not bool:
        raise ValueError("The cook command is outside its supported range.")
    _within(burner.index, 0, MAX_BURNERS - 1)
    # A burner that is off has no level.
    _within(burner.intensity, 0, 255 if burner.is_on else 0)
    state = _BURNER_ON if burner.is_on else _BURNER_OFF
    fields = [1, 1, burner.index, 2, 1, state, 3, 1, burner.intensity, 4, 1, burner.locked]
    return bytes([4, len(fields), *fields])


def _session_payload(action: int, slot: int, plan_id: int, version: int) -> bytes:
    if version >= 11:
        return (
            bytes([1, 1, action, 2, 1, PROBE_SESSION, 3, 1, slot, 4, 16])
            + SIMPLE_PROGRAM_ID
            + struct.pack("<BBI", 5, 4, plan_id)
        )
    return SIMPLE_PROGRAM_ID + bytes([plan_id, action, PROBE_SESSION, slot])


def _plan_payload(slot: int, plan_id: int, target_dc: int, version: int) -> bytes:
    count = "H" if version >= 11 else "B"
    return (
        SIMPLE_PROGRAM_ID
        + struct.pack("<I" if version >= 11 else "<B", plan_id)
        + bytes([0, PROBE_SESSION, slot])  # The plan fits in the first chunk.
        + bytes([len(_PLAN_TITLE)])
        + _PLAN_TITLE
        + b"\x00"  # No estimated-time curve.
        + struct.pack("<" + count * 2, 1, _PLAN_STEP)
        + struct.pack("<IhB", 0, _NO_CAVITY_TARGET, 1)
        + struct.pack("<iBB", target_dc, _PROBE_TEMPERATURE_ABOVE, _ANY_TRIGGER)
        + (b"\x00" if version >= 10 else b"")  # No cook mode.
        + struct.pack("<" + count, 0)  # No prompts.
    )


def encode_cook_command(command: CookCommand, version: int) -> tuple[int, bytes]:
    """Return the message type and payload of one validated command."""

    if type(version) is not int or version not in SUPPORTED_PROGRAM_VERSIONS:
        raise ValueError("The controller's message version is not supported.")
    match command:
        case StartTimer(slot, minutes):
            _within(slot, 0, TIMER_COUNT - 1)
            _within(minutes, MIN_TIMER_MINUTES, MAX_TIMER_MINUTES)
            return TIMER_COMMAND, struct.pack("<BBI", slot, _TIMER_START, minutes * 60_000)
        case ResetTimer(slot):
            _within(slot, 0, TIMER_COUNT - 1)
            return TIMER_COMMAND, struct.pack("<BBI", slot, _TIMER_RESET, 0)
        case SendProbeTarget(slot, plan_id, target_dc):
            _within(slot, 0, MAX_PROBE_SLOTS - 1)
            _within(plan_id, 1, MAX_SIMPLE_PLAN_ID)
            _within(target_dc, MIN_TARGET_DC, MAX_TARGET_DC)
            return PLAN_COMMAND, _plan_payload(slot, plan_id, target_dc, version)
        case StartProbeTarget(slot, plan_id):
            _within(slot, 0, MAX_PROBE_SLOTS - 1)
            _within(plan_id, 1, MAX_SIMPLE_PLAN_ID)
            return SESSION_COMMAND, _session_payload(_SESSION_START, slot, plan_id, version)
        case RemoveProbeTarget(slot, plan_id):
            _within(slot, 0, MAX_PROBE_SLOTS - 1)
            # The Weber app may have chosen this ID, so allow the full field.
            _within(plan_id, 0, 0xFFFFFFFF if version >= 11 else 0xFF)
            return SESSION_COMMAND, _session_payload(_SESSION_REMOVE, slot, plan_id, version)
        case SetDisplayName(name) if valid_display_name(name):
            encoded = name.encode("utf-8")
            return SETTINGS_COMMAND, bytes([_NAME_SETTING, len(encoded)]) + encoded
        case SetTemperatureUnit(fahrenheit) if type(fahrenheit) is bool:
            return SETTINGS_COMMAND, bytes([_UNIT_SETTING, 1, fahrenheit])
        case SetDisplayContent(content) if version >= DISPLAY_CONTENT_VERSION:
            _within(content, 1, 3)
            return SETTINGS_COMMAND, bytes([_DISPLAY_CONTENT_SETTING, 1, content])
        case ToggleLight():
            return SETTINGS_COMMAND, bytes([_LIGHT_SETTING, 1, 1])
        # Older messages carry no mode, so they can't ask for either of these.
        case SetGrillTemperature(target_dc) if version >= COOK_MODE_VERSION:
            _within(target_dc, MIN_GRILL_DC, MAX_GRILL_DC)
            if version >= 11:
                return COOK_MODE_COMMAND, struct.pack("<BBBBBh", 1, 1, _GRILL_MODE, 2, 2, target_dc)
            return COOK_MODE_COMMAND, struct.pack("<Bh", _GRILL_MODE, target_dc)
        case SetBurners(burners) if version >= BURNER_VERSION and 0 < len(burners) <= MAX_BURNERS:
            # No temperature and no ignition request.
            return COOK_MODE_COMMAND, bytes([1, 1, _MANUAL_MODE]) + b"".join(
                _burner_payload(burner) for burner in burners
            )
        case ShutDown() if version >= COOK_MODE_VERSION:
            # Mode zero, with no temperature, burner or ignition request.
            if version >= 11:
                return COOK_MODE_COMMAND, bytes([1, 1, 0])
            return COOK_MODE_COMMAND, struct.pack("<Bh", 0, _NO_CAVITY_TARGET)
    raise ValueError("Only supported cook commands are permitted.")
