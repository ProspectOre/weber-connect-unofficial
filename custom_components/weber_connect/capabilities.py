"""Authenticated appliance capabilities shared across product names."""

from __future__ import annotations

from dataclasses import dataclass

from .cook_commands import BURNER_VERSION, COOK_MODE_VERSION, DISPLAY_CONTENT_VERSION, MAX_BURNERS
from .saber_frames import parse_tlv

_CONTROL_INTERFACES = 8
_PROBE_LIMITS = 13
_GRILL_LIMITS = 14
_CAPABILITY_BITS = 21
_LIGHT_INTERFACE_BIT = 1 << 1
_SMART_VALVE_INTERFACE_BIT = 1 << 2
_SHUTDOWN_BIT = 1 << 2
_DISPLAY_CONTENT_BIT = 1 << 15

# ApplianceCapabilitiesTLV_TLVKt in Android 2.12.0.2665. Deliberately omit
# serial/SKU strings and actuator specifications from the persisted summary.
_FIELDS = {
    1: ("probe_count", 1),
    2: ("burner_count", 1),
    6: ("region", 1),
    8: ("control_interfaces", 8),
    9: ("sensor_interfaces", 8),
    12: ("device_class", 1),
    21: ("capability_bits", 8),
    22: ("stop_cooking_duration_ms", 4),
    23: ("fuel_type", 1),
    24: ("max_wireless_probes", 1),
}


def parse_capabilities(payload: bytes) -> dict[str, int]:
    """Decode bounded, complete TLV records without assuming product support."""

    fields = parse_tlv(payload)
    if -1 in fields:
        raise ValueError("Appliance capabilities contain incomplete or excessive TLV records.")
    result: dict[str, int] = {}
    for tag, (name, width) in _FIELDS.items():
        values = fields.get(tag)
        if values is None:
            continue
        if len(values) != 1 or len(values[0]) != width:
            raise ValueError("Appliance capabilities contain an invalid scalar field.")
        result[name] = int.from_bytes(values[0], "little")
    return result


@dataclass(frozen=True, slots=True)
class TemperatureLimits:
    """The tenths of a degree Celsius a controller accepts for one target."""

    minimum_dc: int
    maximum_dc: int
    identifier: int | None = None


@dataclass(frozen=True, slots=True)
class ReportedControls:
    """The optional controls one controller says it has. Nothing is assumed."""

    light: bool = False
    shutdown: bool = False
    smart_valves: bool = False
    display_content: bool = False
    grill_limits: tuple[TemperatureLimits, ...] = ()
    burner_inventory: tuple[tuple[int, int], ...] = ()
    # Listed burners that report no levels, so none can be chosen for them.
    burners_without_levels: frozenset[int] = frozenset()


# An empty tuple means the device did not supply a range. An empty intersection
# means it did supply one, but no target can safely be chosen from it.
_UNUSABLE_LIMITS = (TemperatureLimits(0, 0),)


def parse_probe_limits(payload: bytes) -> tuple[TemperatureLimits, ...]:
    """Return the usable probe target limits a controller reports."""

    fields = parse_tlv(payload)
    if -1 in fields:
        return _UNUSABLE_LIMITS
    records = fields.get(_PROBE_LIMITS, [])
    return _limits(records) if records else ()


def _limits(records: list[bytes]) -> tuple[TemperatureLimits, ...]:
    limits = []
    for record in records:
        fields = parse_tlv(record)
        if -1 in fields:
            return _UNUSABLE_LIMITS
        lows, highs, identifiers = (fields.get(tag, []) for tag in (1, 2, 5))
        if identifiers and (len(identifiers) != 1 or len(identifiers[0]) != 1):
            return _UNUSABLE_LIMITS
        identifier = identifiers[0][0] if identifiers else None
        clear = all(len(values) == 1 and len(values[0]) == 2 for values in (lows, highs))
        minimum = int.from_bytes(lows[0], "little", signed=True) if clear else 0
        maximum = int.from_bytes(highs[0], "little", signed=True) if clear else 0
        # A record that names its probe rules out that probe alone.
        limits.append(
            TemperatureLimits(minimum, maximum, identifier)
            if minimum < maximum
            else TemperatureLimits(0, 0, identifier)
        )
    return tuple(limits)


def _burners(
    fields: dict[int, list[bytes]],
) -> tuple[tuple[tuple[int, int], ...], frozenset[int]]:
    """Read a complete, uniquely indexed inventory, and which burners have no levels."""

    unclear: tuple[tuple[tuple[int, int], ...], frozenset[int]] = ((), frozenset())
    counts = fields.get(2, [])
    records = fields.get(17, [])
    if not 0 < len(records) <= MAX_BURNERS:
        return unclear
    if counts and (len(counts) != 1 or len(counts[0]) != 1 or len(records) != counts[0][0]):
        return unclear
    inventory: dict[int, int] = {}
    without_levels = set()
    for record in records:
        parts = parse_tlv(record)
        if -1 in parts or any(
            len(parts.get(tag, [])) != 1 or len(parts[tag][0]) != 1 for tag in (1, 2, 3)
        ):
            return unclear
        index, kind = parts[1][0][0], parts[2][0][0]
        if index in inventory:
            return unclear
        inventory[index] = kind
        if parts[3][0][0] == 0:
            without_levels.add(index)
    return tuple(sorted(inventory.items())), frozenset(without_levels)


def parse_reported_controls(payload: bytes, version: int) -> ReportedControls:
    """Return the optional controls in one complete capability report.

    A control that this message version can't carry counts as missing.
    """

    fields = parse_tlv(payload)
    if -1 in fields:
        return ReportedControls()

    def bits(tag: int) -> int:
        values = fields.get(tag, [])
        clear = len(values) == 1 and len(values[0]) == 8
        return int.from_bytes(values[0], "little") if clear else 0

    capabilities, interfaces = bits(_CAPABILITY_BITS), bits(_CONTROL_INTERFACES)
    grill_limits = _limits(fields.get(_GRILL_LIMITS, [])) if version >= COOK_MODE_VERSION else ()
    burners, without_levels = _burners(fields) if version >= BURNER_VERSION else ((), frozenset())
    return ReportedControls(
        light=bool(interfaces & _LIGHT_INTERFACE_BIT),
        smart_valves=version >= BURNER_VERSION and bool(interfaces & _SMART_VALVE_INTERFACE_BIT),
        shutdown=version >= COOK_MODE_VERSION and bool(capabilities & _SHUTDOWN_BIT),
        display_content=version >= DISPLAY_CONTENT_VERSION
        and bool(capabilities & _DISPLAY_CONTENT_BIT),
        grill_limits=grill_limits
        if all(limit.minimum_dc < limit.maximum_dc for limit in grill_limits)
        else (),
        burner_inventory=burners,
        burners_without_levels=without_levels,
    )
