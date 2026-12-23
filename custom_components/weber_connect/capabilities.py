"""Authenticated appliance capabilities shared across product names."""

from __future__ import annotations

from dataclasses import dataclass

from .saber_frames import parse_tlv

_PROBE_LIMITS = 13
_CAPABILITY_BITS = 21
_SHUTDOWN_BIT = 1 << 2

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
    """The tenths of a degree Celsius a controller accepts for one probe."""

    minimum_dc: int
    maximum_dc: int
    identifier: int | None = None


def parse_probe_limits(payload: bytes) -> tuple[TemperatureLimits, ...]:
    """Return the usable probe target limits a controller reports."""

    limits = []
    for record in parse_tlv(payload).get(_PROBE_LIMITS, []):
        fields = {tag: values[-1] for tag, values in parse_tlv(record).items()}
        low, high, identifier = (fields.get(tag, b"") for tag in (1, 2, 5))
        if len(low) != 2 or len(high) != 2:
            continue
        minimum = int.from_bytes(low, "little", signed=True)
        maximum = int.from_bytes(high, "little", signed=True)
        if minimum < maximum:
            limits.append(
                TemperatureLimits(minimum, maximum, identifier[0] if len(identifier) == 1 else None)
            )
    return tuple(limits)


def reports_shutdown(payload: bytes) -> bool:
    """Whether a controller says it can shut itself down."""

    fields = parse_tlv(payload)
    values = fields.get(_CAPABILITY_BITS, [])
    return (
        -1 not in fields
        and len(values) == 1
        and len(values[0]) == 8
        and bool(int.from_bytes(values[0], "little") & _SHUTDOWN_BIT)
    )
