"""Bounded decoding of the alerts that a Weber device pushes."""

from __future__ import annotations

from dataclasses import dataclass

from .const import MAX_PROBE_SLOTS
from .cook_commands import TIMER_COUNT
from .saber_frames import parse_tlv

ALERT_MESSAGE = 0x81
# Older versions use a fixed layout without named fields.
OLDEST_ALERT_VERSION = 10

PROBE_DISCONNECTED = "probe_disconnected"
COOK_FINISHED = "cook_finished"
TIMER_FINISHED = "timer_finished"
GRILL_TEMPERATURE_REACHED = "grill_temperature_reached"
DEVICE_ERROR = "device_error"
ALERT_TYPES = [
    PROBE_DISCONNECTED,
    COOK_FINISHED,
    TIMER_FINISHED,
    GRILL_TEMPERATURE_REACHED,
    DEVICE_ERROR,
]

PROBE_SESSION, TIMED_SESSION, TIMER_SESSION = 1, 2, 3


@dataclass(frozen=True, slots=True)
class Alert:
    """What happened, and the probe, timer or error it is about."""

    event_type: str
    details: dict[str, int]


def _session_alert(value: bytes, tag: int, version: int) -> Alert | None:
    # Program-bearing records have a different layout from duration records.
    sizes = {5: (24, 27), 6: (7, 7), 7: (20, 23), 9: (25, 28)}
    if version not in (10, 11) or len(value) < sizes[tag][version - 10]:
        return None
    kind, slot = value[0], value[1]
    if tag != 6 and kind == PROBE_SESSION and slot < MAX_PROBE_SLOTS:
        return Alert(PROBE_DISCONNECTED if tag == 7 else COOK_FINISHED, {"probe_number": slot + 1})
    if tag != 7 and kind == TIMED_SESSION:
        return Alert(COOK_FINISHED, {})
    if tag == 6 and kind == TIMER_SESSION and slot < TIMER_COUNT:
        return Alert(TIMER_FINISHED, {"timer_number": slot + 1})
    return None


def parse_alert(payload: bytes, message_version: int) -> Alert | None:
    """Return the first alert in a message, or None if it has none that we use."""

    if message_version < OLDEST_ALERT_VERSION:
        return None
    fields = parse_tlv(payload)
    if -1 in fields:
        return None
    for tag, values in fields.items():
        value = values[0]
        alert = None
        if tag == 1 and value:
            # The device sends only a number. Weber's online product data explains it.
            alert = Alert(DEVICE_ERROR, {"error_code": value[0]})
        elif tag == 3 and len(value) >= 2:
            alert = Alert(GRILL_TEMPERATURE_REACHED, {})
        elif tag in (5, 6, 7, 9):
            alert = _session_alert(value, tag, message_version)
        if alert is not None:
            return alert
    return None
