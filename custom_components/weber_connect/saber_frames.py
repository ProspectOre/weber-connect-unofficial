#!/usr/bin/env python3
"""Helpers for Weber/June Saber BLE frames.

This implements the observable transport and "null session" wrapper used by
the Weber Connect Android app. It does not implement the JOSL secure-session
decryptor; encrypted response bodies are identified and left as ciphertext.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

APPLIANCE_SERVICE_UUID = "01014a75-6e65-81de-a4b2-940b4c6f6b69"
STATUS_UUID = "31014a75-6e65-81de-a4b2-940b4c6f6b69"
NOTIFICATION_UUID = "31024a75-6e65-81de-a4b2-940b4c6f6b69"
COMMAND_UUID = "31034a75-6e65-81de-a4b2-940b4c6f6b69"
SESSION_UUID = "31044a75-6e65-81de-a4b2-940b4c6f6b69"
RESPONSE_UUID = "31084a75-6e65-81de-a4b2-940b4c6f6b69"

DEFAULT_MESSAGE_VERSION = 11

OUTGOING_TYPES = {
    0x01: "OUTGOING_SESSION_COMMAND",
    0x02: "OUTGOING_TIMER_COMMAND",
    0x04: "OUTGOING_PLAN_PAYLOAD",
    0x05: "OUTGOING_FETCH_STATUS",
    0x06: "OUTGOING_FETCH_SESSION_DETAILS",
    0x07: "OUTGOING_FETCH_APPLIANCE_STATUS",
    0x08: "OUTGOING_PROXY_RESPONSE",
    0x09: "OUTGOING_SET_DEVICE_SETTINGS",
    0x0A: "OUTGOING_PAIRING_REQUEST",
    0x0B: "OUTGOING_FETCH_PROGRAM_DETAILS",
    0x0C: "OUTGOING_SET_COOK_MODE",
    0x0D: "OUTGOING_CONFIGURE_WIFI",
    0x0E: "OUTGOING_FETCH_APPLIANCE_CAPABILITIES",
    0x0F: "OUTGOING_SCAN_WIFI_NETWORKS",
    0x10: "OUTGOING_APPLIANCE_COMMAND",
    0x12: "OUTGOING_SET_VALVE_INTENSITIES",
    0x13: "OUTGOING_SET_AUXILIARY_BURNER_BEHAVIOR",
    0x14: "OUTGOING_CANCEL_IGNITION_REQUEST",
    0x15: "OUTGOING_PROVISIONING_RECORD",
    0x18: "OUTGOING_PROBE_LINKING_REQUEST",
    0x19: "OUTGOING_FETCH_LINKED_PROBES",
    0x70: "OUTGOING_HANDSHAKE_GREETING",
}

INCOMING_TYPES = {
    0x80: "INCOMING_STATUS",
    0x81: "INCOMING_NOTIFICATION",
    0x82: "INCOMING_SESSION_DETAILS",
    0x83: "INCOMING_APPLIANCE_STATUS",
    0x84: "INCOMING_PROXY_REQUEST",
    0x85: "INCOMING_PAIRING_RESPONSE",
    0x86: "INCOMING_PROGRAM_DETAILS",
    0x87: "INCOMING_ERROR_MESSAGE",
    0x88: "INCOMING_APPLIANCE_CAPABILITIES",
    0x89: "INCOMING_WIFI_SCAN_RESULTS",
    0x8A: "INCOMING_PROVISIONING_RESPONSE",
    0x8C: "INCOMING_PROBE_LINKING_RESPONSE",
    0x8D: "INCOMING_LINKED_PROBES_RESPONSE",
    0xF0: "INCOMING_HANDSHAKE_REQUIRED",
    0xF1: "INCOMING_PAIRING_REQUIRED",
    0xF2: "INCOMING_HANDSHAKE_SUCCESS",
}

PAIRING_RESPONSE_STATUS = {
    0x00: "CONFIRMED",
    0x01: "REJECTED",
    0x02: "TIMED_OUT",
}

ERROR_TYPES = {
    0x00: "UNSUPPORTED_MESSAGE_VERSION",
    0x01: "INVALID_APPLIANCE_STATE",
    0xFF: "UNKNOWN",
}


@dataclass(frozen=True)
class AppliancePayload:
    message_version: int
    type_value: int
    type_name: str
    payload_hex: str
    payload_length: int
    parsed_payload: dict[str, Any] | None = None


@dataclass(frozen=True)
class EncryptionEnvelope:
    header_byte: int
    message_count: int
    verification_code: int
    message_type: int
    body_length: int
    body_hex: str
    footer_crc8: int
    calculated_crc8: int
    crc_ok: bool
    tail_byte: int
    body_plain_candidate: AppliancePayload | None
    extra_hex: str


@dataclass(frozen=True)
class TransportFrame:
    sequence: int
    length: int
    length_ok: bool
    envelope: EncryptionEnvelope | None
    payload_hex: str
    extra_hex: str


def bytes_to_hex(data: bytes) -> str:
    return data.hex(":")


def hex_to_bytes(text: str) -> bytes:
    cleaned = (
        text.replace(":", "")
        .replace(" ", "")
        .replace("\n", "")
        .replace("\t", "")
        .removeprefix("0x")
    )
    if len(cleaned) % 2:
        raise ValueError("hex input must have an even number of digits")
    return bytes.fromhex(cleaned)


def crc8(data: bytes, initial: int = 0) -> int:
    """JOSL CRC-8 used in the Saber envelope footer.

    The native library uses a reflected bit loop with polynomial constant
    0x8c, equivalent to CRC-8/MAXIM-DOW with an initial value of zero.
    """

    crc = initial & 0xFF
    for value in data:
        byte = value
        for _ in range(8):
            mix = (crc ^ byte) & 0x01
            crc >>= 1
            if mix:
                crc ^= 0x8C
            byte >>= 1
        crc &= 0xFF
    return crc


def type_name(type_value: int) -> str:
    return INCOMING_TYPES.get(type_value) or OUTGOING_TYPES.get(type_value) or "UNKNOWN"


def build_appliance_payload(
    message_version: int,
    type_value: int,
    payload: bytes = b"",
) -> bytes:
    return bytes([message_version & 0xFF, type_value & 0xFF]) + payload


def build_handshake_body(companion_id_hex: str, nonce: bytes) -> bytes:
    companion_id = hex_to_bytes(companion_id_hex)
    if len(companion_id) != 16:
        raise ValueError("companion id must be 16 bytes / 32 hex characters")
    if len(nonce) != 32:
        raise ValueError("nonce must be 32 bytes")
    return companion_id + nonce


def build_josl_string(text: str, max_byte_length: int = 32) -> bytes:
    """Build the app's one-byte-length UTF-8 string field."""

    value = text or ""
    while len(value.encode("utf-8")) > max_byte_length:
        value = value[1:]
    encoded = value.encode("utf-8")
    return bytes([len(encoded)]) + encoded


def build_pairing_body(
    companion_id_hex: str,
    companion_public_key_hex: str,
    display_name: str,
) -> bytes:
    companion_id = hex_to_bytes(companion_id_hex)
    companion_public_key = hex_to_bytes(companion_public_key_hex)
    if len(companion_id) != 16:
        raise ValueError("companion id must be 16 bytes / 32 hex characters")
    if len(companion_public_key) != 64:
        raise ValueError("companion public key must be 64 bytes / 128 hex characters")
    return companion_id + companion_public_key + build_josl_string(display_name)


def wrap_null_session(appliance_payload: bytes, message_type: int = 0) -> bytes:
    """Wrap a plaintext appliance payload with the app's null-session envelope."""

    body_length = len(appliance_payload)
    header = bytes([0xAB, 0x00, 0x00, message_type & 0xFF]) + body_length.to_bytes(
        2,
        "little",
    )
    crc = crc8(header[1:] + appliance_payload)
    return header + appliance_payload + bytes([crc, 0x54])


def build_transport_frame(sequence: int, wrapped_payload: bytes) -> bytes:
    return (
        int(sequence).to_bytes(4, "little", signed=False)
        + len(wrapped_payload).to_bytes(2, "little")
        + wrapped_payload
    )


def build_command_frame(
    sequence: int,
    message_version: int,
    type_value: int,
    payload: bytes = b"",
    message_type: int = 0,
) -> bytes:
    appliance_payload = build_appliance_payload(message_version, type_value, payload)
    return build_transport_frame(sequence, wrap_null_session(appliance_payload, message_type))


def parse_appliance_payload(body: bytes) -> AppliancePayload | None:
    if len(body) < 2:
        return None
    type_value = body[1]
    payload = body[2:]
    parsed_payload = parse_known_payload(type_value, payload)
    return AppliancePayload(
        message_version=body[0],
        type_value=type_value,
        type_name=type_name(type_value),
        payload_hex=bytes_to_hex(payload),
        payload_length=len(payload),
        parsed_payload=parsed_payload,
    )


def parse_known_payload(type_value: int, payload: bytes) -> dict[str, Any] | None:
    if type_value == 0x80:
        return parse_cook_session_status_payload(payload)
    if type_value == 0x83:
        return parse_appliance_status_payload(payload)
    if type_value == 0x85 and len(payload) >= 81:
        status = payload[80]
        return {
            "kind": "pairing_response",
            "appliance_id": bytes_to_hex(payload[:16]),
            "appliance_public_key": bytes_to_hex(payload[16:80]),
            "status_value": status,
            "status": PAIRING_RESPONSE_STATUS.get(status, "UNKNOWN"),
            "extra_hex": bytes_to_hex(payload[81:]),
        }
    if type_value == 0x87:
        return parse_error_payload(payload)
    return None


SESSION_STATES = {
    0: "UNKNOWN",
    1: "IDLE",
    2: "PROBED",
    3: "PRIMED",
    4: "READY",
    5: "ACTIVE",
    6: "PAUSED",
    7: "COMPLETE",
    8: "ERROR",
    9: "ACTIVE_FIXED",
    10: "PREHEAT",
}

COOK_MODES = {
    0: "unknown",
    1: "grill",
    2: "smoke_boost",
    3: "preheat",
    4: "indirect",
    5: "custom",
    6: "simple",
    7: "manual",
    8: "sear",
    9: "steam",
    10: "warm",
    11: "pizza",
    12: "clean",
}

CLOUD_CONNECTION_STATES = {
    0: "unknown",
    1: "disconnected",
    2: "connecting",
    3: "connected",
}

WIFI_CONNECTION_STATES = {
    0: "unknown",
    1: "connecting",
    2: "connected",
    3: "network_not_found",
    4: "invalid_password",
    5: "unsupported_network_type",
    6: "timed_out",
    7: "disabled",
    8: "invalid_password_format",
}

DEVICE_STATES = {
    0: "idle",
    1: "active",
    2: "shutting_down",
    3: "off",
}

TEMPERATURE_UNITS = {
    0: "celsius",
    1: "fahrenheit",
}

DISPLAY_CONTENT = {
    1: "time_remaining",
    2: "probe_temperature",
    3: "both",
}

FUEL_LEVELS = {
    0: "unknown",
    1: "full",
    2: "full_to_half",
    3: "half_to_quarter",
    4: "quarter_to_low",
    5: "low",
}

HEATING_STATES: dict[int | None, str] = {
    0: "at_temperature",
    1: "heating",
    2: "cooling",
}

FIRMWARE_UPDATE_STATES = {
    0: "unknown",
    1: "up_to_date",
    2: "available",
    3: "downloaded",
    4: "downloading",
    # The device names its reason for failing. None of them can be acted on here.
    **dict.fromkeys(range(5, 13), "failed"),
    13: "checking",
    14: "installing",
    15: "awaiting_restart",
    16: "restarting",
}
FIRMWARE_UPDATE_NOT_RUNNING = {"up_to_date", "available", "checking", "failed"}

PROBE_TYPES = {
    0: "UNKNOWN",
    1: "WIRED",
    2: "WIRELESS",
    3: "AMBIENT",
}

BURNER_TYPES = {
    0: "unknown",
    1: "charcoal",
    2: "electric_burner",
    3: "gas_burner",
    4: "gas_sear_station",
    5: "gas_side_burner",
    6: "gas_smoke_box_burner",
    7: "ir_rotisserie",
    8: "pellet_pot",
    9: "gas_burner_flame_sense",
    10: "gas_burner_uart_flame_sense",
    11: "sear_burner_flame_sense",
    12: "sear_burner_uart_flame_sense",
    13: "ir_burner_flame_sense",
    14: "ir_burner_uart_flame_sense",
}

BURNER_STATES = {
    0: "unknown",
    1: "off",
    2: "on",
    3: "ignition_requested",
}


MAX_TLV_RECORDS = 128


def parse_tlv(payload: bytes, *, strict: bool = False) -> dict[int, list[bytes]]:
    """Parse Weber's records of a one-byte tag, a length and a value.

    The length is one byte. When that byte is 255, the next two hold the length.
    """

    fields: dict[int, list[bytes]] = {}
    index = 0
    records = 0
    truncated = False
    while index + 2 <= len(payload):
        if records >= MAX_TLV_RECORDS:
            fields[-1] = [payload[index:]]
            truncated = True
            break
        tag = payload[index]
        length = payload[index + 1]
        start = index + 2
        if length == 0xFF:
            start += 2
            if start > len(payload):
                break
            length = int.from_bytes(payload[index + 2 : start], "little")
        end = start + length
        if end > len(payload):
            break
        fields.setdefault(tag, []).append(payload[start:end])
        index = end
        records += 1
    if index != len(payload) and not truncated:
        fields.setdefault(-1, []).append(payload[index:])
    if strict and -1 in fields:
        raise ValueError("Cook-status TLV container is malformed.")
    return fields


def _lookup(table: dict[int, str], value: int | None) -> str:
    if value is None:
        return "UNKNOWN"
    return table.get(value, "UNKNOWN")


def _optional_lookup(table: dict[int, str], value: int | None) -> str | None:
    if value is None:
        return None
    return table.get(value, "unknown")


def _idealized_level(value: int | None, stops: int) -> int | None:
    """Convert Weber's unsigned idealized 0-255 range to a discrete level."""

    if value is None:
        return None
    return (value * stops) // 256 + 1


def _last(fields: dict[int, list[bytes]], tag: int) -> bytes | None:
    values = fields.get(tag)
    return values[-1] if values else None


def _u8(value: bytes | None) -> int | None:
    return value[0] if value else None


def _i16(value: bytes | None) -> int | None:
    if value is None or len(value) < 2:
        return None
    return int.from_bytes(value[:2], "little", signed=True)


def _u16(value: bytes | None) -> int | None:
    if value is None or len(value) < 2:
        return None
    return int.from_bytes(value[:2], "little", signed=False)


def _u32(value: bytes | None) -> int | None:
    if value is None or len(value) < 4:
        return None
    return int.from_bytes(value[:4], "little", signed=False)


def _ms_to_s(value: bytes | None) -> int | None:
    """Read a session time. Controllers count these in milliseconds."""

    milliseconds = _u32(value)
    return None if milliseconds is None else milliseconds // 1000


def _versioned_uint(
    fields: dict[int, list[bytes]], modern_tag: int, legacy_tag: int, size: int
) -> int | None:
    """Prefer a present modern field, including zero, without masking bad widths."""

    value = _last(fields, modern_tag)
    if value is None:
        return _u8(_last(fields, legacy_tag))
    return int.from_bytes(value, "little") if len(value) == size else None


def _i32(value: bytes | None) -> int | None:
    if value is None or len(value) < 4:
        return None
    return int.from_bytes(value[:4], "little", signed=True)


def _u64(value: bytes | None) -> int | None:
    if value is None or len(value) < 8:
        return None
    return int.from_bytes(value[:8], "little", signed=False)


def _text(value: bytes | None) -> str | None:
    if not value:
        return None
    try:
        return value.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _dc_temperature(value: int | None) -> dict[str, float | int] | None:
    """Convert deci-Celsius to Celsius/Fahrenheit."""

    if value is None or value == -32768:
        return None
    celsius = value / 10.0
    fahrenheit = celsius * 9.0 / 5.0 + 32.0
    return {
        "dc": value,
        "c": round(celsius, 1),
        "f": round(fahrenheit, 1),
    }


def _temperature_fields(value: int | None, prefix: str) -> dict[str, float | int | None]:
    converted = _dc_temperature(value)
    if converted is None:
        return {
            f"{prefix}_dc": value,
            f"{prefix}_c": None,
            f"{prefix}_f": None,
        }
    return {
        f"{prefix}_dc": converted["dc"],
        f"{prefix}_c": converted["c"],
        f"{prefix}_f": converted["f"],
    }


def parse_probe_session_status_tlv(payload: bytes, *, strict: bool = False) -> dict[str, Any]:
    """Parse a ProbeSessionStatusTLV nested inside INCOMING_STATUS."""

    fields = parse_tlv(payload, strict=strict)
    slot_index = _u8(_last(fields, 1))
    state_value = _u8(_last(fields, 12))
    # Tag 4 is the legacy plan ID, never a fallback for the probe type.
    # OEM ProbeSessionStatusKt defaults missing tag 19 to a wired probe.
    probe_type_data = _last(fields, 19)
    if probe_type_data is None:
        probe_type_value: int | None = 1
    else:
        probe_type_value = probe_type_data[0] if len(probe_type_data) == 1 else None
    probe_temp_dc = _i16(_last(fields, 10))
    segment_temps = [_i16(item) for item in fields.get(23, [])]

    row: dict[str, Any] = {
        "slot_index": slot_index,
        "probe_number": slot_index + 1 if slot_index is not None else None,
        "label": f"Probe {slot_index + 1}" if slot_index is not None else "Probe",
        "session_id": _u8(_last(fields, 2)),
        # OEM ProbeSessionStatusKt reads a missing program ID as all zeros, the ID
        # that a target set by hand uses.
        "program_id_hex": bytes_to_hex(fields.get(3, [bytes(16)])[-1]) or None,
        "plan_id": _versioned_uint(fields, 16, 4, 4),
        "time_remaining_s": _ms_to_s(_last(fields, 5)),
        "time_elapsed_s": _ms_to_s(_last(fields, 6)),
        "step_id": _versioned_uint(fields, 17, 7, 2),
        "prompt_time_remaining_s": _ms_to_s(_last(fields, 8)),
        "prompt_time_elapsed_s": _ms_to_s(_last(fields, 9)),
        "prompt_id": _versioned_uint(fields, 18, 11, 2),
        "state_value": state_value,
        "state": _lookup(SESSION_STATES, state_value),
        "probe_type_value": probe_type_value,
        "probe_type": _lookup(PROBE_TYPES, probe_type_value),
        "serial_number": _text(_last(fields, 20)),
        "sku": _text(_last(fields, 21)),
        "battery_level": _u8(_last(fields, 22)),
        "active_events": [_u16(item) for item in fields.get(13, [])],
        "raw_tlv_hex": bytes_to_hex(payload),
    }
    row.update(_temperature_fields(probe_temp_dc, "probe_temp"))
    row.update(_temperature_fields(_i16(_last(fields, 24)), "case_temp"))
    row.update(_temperature_fields(_i16(_last(fields, 25)), "ambient_temp"))
    row["segment_temps"] = [_dc_temperature(value) for value in segment_temps if value is not None]
    if -1 in fields:
        row["unparsed_tail_hex"] = bytes_to_hex(fields[-1][-1])
    return row


def probe_progress_only(before: dict[str, Any], after: dict[str, Any], *, running: bool) -> bool:
    """Allow probe progress without losing identity or unknown wire fields."""

    # A slot omitted from either report is not a probe with no reading.
    if not before or not after:
        return False
    missing = before["probe_temp_c"] is None and after["probe_temp_c"] is None
    changes = ["raw_tlv_hex", "probe_temp_dc", "probe_temp_c", "probe_temp_f"]
    wireless = before["probe_type"] == "WIRELESS"
    battery_changed = wireless and before["battery_level"] != after["battery_level"]
    if battery_changed:
        changes.append("battery_level")
    if wireless:
        changes.append("segment_temps")
        for sensor in ("case_temp", "ambient_temp"):
            changes.extend((f"{sensor}_dc", f"{sensor}_c", f"{sensor}_f"))
    probed = before["state"] == "PROBED"
    if running:
        changes.extend(("time_remaining_s", "time_elapsed_s"))
    elif probed:
        changes.append("time_elapsed_s")
    if before | {k: after.get(k) for k in changes} != after:
        return False

    reports = []
    for row in (before, after):
        fields = parse_tlv(hex_to_bytes(row["raw_tlv_hex"]), strict=True)
        if battery_changed:
            # Accept exactly one percentage on each side. The decoder alone
            # would also accept the first byte of the last occurrence.
            level = row["battery_level"]
            if level is None or not 0 <= level <= 100 or fields.pop(22, []) != [bytes([level])]:
                return False
        # A clear needs the same plan but no temperature. A new target still
        # requires a usable reading. Keep matching absences or sentinels in
        # the raw comparison so a transition between them remains a conflict.
        if not (missing and fields.get(10, []) in ([], [b"\x00\x80"])):
            readings = fields.pop(10, [])
            if len(readings) != 1 or len(readings[0]) != 2 or row["probe_temp_c"] is None:
                return False
        reports.append(fields)

    first, second = reports
    # A connected probe can still count elapsed milliseconds after its target
    # was removed. Only running plans may acquire or revise an estimate.
    if running or (probed and first.get(6) != second.get(6)):
        elapsed: list[int | None] = []
        for fields in reports:
            if running and 5 not in fields and 6 not in fields:
                elapsed.append(None)
                continue
            for tag in (5, 6):
                values = fields.get(tag, [])
                if len(values) != 1 or len(values[0]) != 4:
                    return False
            if probed and fields[5] != [bytes(4)]:
                return False
            del fields[5]
            elapsed.append(int.from_bytes(fields.pop(6)[0], "little"))

        # Once known, elapsed time must remain present and never decrease.
        earlier, later = elapsed
        if earlier is not None and (later is None or later < earlier):
            return False

    if wireless:
        # Segments repeat. Case and ambient have a single reading each.
        # Keep the same sensors and reject missing or invalid replacements.
        for tag in (23, 24, 25):
            old, new = first.pop(tag, []), second.pop(tag, [])
            if old == new:
                continue
            if len(old) != len(new) or (tag != 23 and len(new) != 1):
                return False
            for left, right in zip(old, new, strict=True):
                # Another segment can remain unavailable throughout.
                if left != right and any(
                    len(raw) != 2 or _dc_temperature(_i16(raw)) is None for raw in (left, right)
                ):
                    return False
    return first == second


def parse_timed_session_status_tlv(payload: bytes, *, strict: bool = False) -> dict[str, Any]:
    """Parse a non-probe timed cook session nested inside INCOMING_STATUS."""

    return _timed_session(parse_tlv(payload, strict=strict))


def _timed_session(fields: dict[int, list[bytes]]) -> dict[str, Any]:
    slot_index = _u8(_last(fields, 1))
    state_value = _u8(_last(fields, 12))
    return {
        "slot_index": slot_index,
        "slot_number": slot_index + 1 if slot_index is not None else None,
        "session_id": _u8(_last(fields, 2)),
        "time_remaining_s": _ms_to_s(_last(fields, 5)),
        "time_elapsed_s": _ms_to_s(_last(fields, 6)),
        "prompt_time_remaining_s": _ms_to_s(_last(fields, 8)),
        "prompt_time_elapsed_s": _ms_to_s(_last(fields, 9)),
        "state_value": state_value,
        "state": _lookup(SESSION_STATES, state_value),
    }


def parse_timer_session_status_tlv(payload: bytes, *, strict: bool = False) -> dict[str, Any]:
    """Parse a countdown timer nested inside INCOMING_STATUS."""

    fields = parse_tlv(payload, strict=strict)
    slot_index = _u8(_last(fields, 1))
    state_value = _u8(_last(fields, 12))
    return {
        "slot_index": slot_index,
        "slot_number": slot_index + 1 if slot_index is not None else None,
        "timer_id": _u8(_last(fields, 2)),
        "time_remaining_s": _ms_to_s(_last(fields, 5)),
        "time_elapsed_s": _ms_to_s(_last(fields, 6)),
        "state_value": state_value,
        "state": _lookup(SESSION_STATES, state_value),
    }


def parse_burner_status_tlv(payload: bytes, *, strict: bool = False) -> dict[str, Any]:
    """Parse one burner status nested inside INCOMING_STATUS."""

    fields = parse_tlv(payload, strict=strict)
    index = _u8(_last(fields, 1))
    type_value = _u8(_last(fields, 2))
    state_value = _u8(_last(fields, 3))
    target_intensity_raw = _u8(_last(fields, 4))
    actual_intensity_raw = _u8(_last(fields, 5))
    intensity_stops = 2 if type_value in {7, 13, 14} else 10
    flame_sensed_value = _u8(_last(fields, 6))
    locked_value = _u8(_last(fields, 7))
    return {
        "index": index,
        "number": index + 1 if index is not None else None,
        "type_value": type_value,
        "type": _optional_lookup(BURNER_TYPES, type_value),
        "state_value": state_value,
        "state": _optional_lookup(BURNER_STATES, state_value),
        "target_intensity_raw": target_intensity_raw,
        "target_intensity": _idealized_level(target_intensity_raw, intensity_stops),
        "actual_intensity_raw": actual_intensity_raw,
        "actual_intensity": _idealized_level(actual_intensity_raw, intensity_stops),
        "flame_sensed": flame_sensed_value > 0 if flame_sensed_value is not None else None,
        "locked": locked_value > 0 if locked_value is not None else None,
    }


def _validate_status_fields(
    payload: bytes, widths: dict[int, int], *, booleans: tuple[int, ...] = ()
) -> dict[int, list[bytes]]:
    """Reject ambiguous scalar fields before they can be used as command evidence."""
    fields = parse_tlv(payload, strict=True)
    for tag, width in widths.items():
        values = fields.get(tag, [])
        if values and (len(values) != 1 or len(values[0]) != width):
            raise ValueError("Cook status contains an invalid scalar field.")
    if any(tag in fields and fields[tag][0][0] > 1 for tag in booleans):
        raise ValueError("Cook status contains an invalid boolean field.")
    return fields


def _grill_session(records: list[bytes]) -> dict[str, Any] | None:
    """Isolate a damaged optional cleaning session from the rest of the cook."""

    if len(records) != 1:
        return None
    try:
        fields = _validate_status_fields(records[0], {1: 1, 2: 1, 5: 4, 6: 4, 8: 4, 9: 4, 12: 1})
    except ValueError:
        return None
    return _timed_session(fields)


def _validate_cook_status(payload: bytes) -> None:
    """Validate command-relevant fields and unique slot identities in a full report."""
    # The grill target, the cook mode and the clock. No command uses the other fields.
    fields = _validate_status_fields(payload, {1: 2, 3: 1, 9: 4, 10: 8})
    for tag, widths, booleans in (
        (4, {1: 1, 2: 1, 3: 16, 4: 1, 7: 1, 10: 2, 12: 1, 16: 4, 17: 2, 19: 1}, ()),
        (6, {1: 1, 2: 1, 5: 4, 6: 4, 12: 1}, ()),
        (7, {1: 1, 2: 1, 3: 1, 4: 1, 5: 1, 6: 1, 7: 1}, (6, 7)),
    ):
        seen = set()
        for row in fields.get(tag, []):
            values = _validate_status_fields(row, widths, booleans=booleans)
            index = values.get(1, [])
            if not index or index[0] in seen:
                raise ValueError("Cook status has an ambiguous slot.")
            seen.add(index[0])


def parse_cook_session_status_payload(payload: bytes, *, strict: bool = False) -> dict[str, Any]:
    """Parse the plaintext body of an INCOMING_STATUS message."""

    fields = parse_tlv(payload, strict=strict)
    evidence_valid = True
    if strict:
        try:
            _validate_cook_status(payload)
        except ValueError:
            evidence_valid = False
    probes = [parse_probe_session_status_tlv(item, strict=strict) for item in fields.get(4, [])]
    timed_sessions = [
        parse_timed_session_status_tlv(item, strict=strict) for item in fields.get(5, [])
    ]
    timers = [parse_timer_session_status_tlv(item, strict=strict) for item in fields.get(6, [])]
    burners = [parse_burner_status_tlv(item, strict=strict) for item in fields.get(7, [])]
    target_cavity_temp_dc = _i16(_last(fields, 1))
    display_cavity_temp_dc = _i16(_last(fields, 2))
    actual_cavity_temp_dc = _i16(_last(fields, 13))

    parsed: dict[str, Any] = {
        "kind": "cook_session_status",
        "probe_count": len(probes),
        "probes": probes,
        "timed_sessions": timed_sessions,
        "timers": timers,
        "burners": burners,
        "cook_mode_value": _u8(_last(fields, 3)),
        "cook_mode": _optional_lookup(COOK_MODES, _u8(_last(fields, 3))),
        "cook_history_session_id_hex": bytes_to_hex(_last(fields, 8) or b"") or None,
        "boot_count": _u32(_last(fields, 9)),
        "time_since_boot_raw": _u64(_last(fields, 10)),
        "simple_intensity_raw": _u8(_last(fields, 11)),
        "simple_intensity": _idealized_level(_u8(_last(fields, 11)), 10),
        "heating_status": HEATING_STATES.get(_u8(_last(fields, 12))),
        "grill_session": _grill_session(fields.get(16, [])),
    }
    if strict:
        parsed["control_evidence_valid"] = evidence_valid
    parsed.update(_temperature_fields(target_cavity_temp_dc, "target_cavity_temp"))
    parsed.update(_temperature_fields(display_cavity_temp_dc, "display_cavity_temp"))
    parsed.update(_temperature_fields(actual_cavity_temp_dc, "actual_cavity_temp"))
    # What a grill shows when set to each unit. Both are in tenths of a degree Celsius.
    for unit, tag in (("fahrenheit", 14), ("celsius", 15)):
        parsed.update(_temperature_fields(_i16(_last(fields, tag)), f"{unit}_display_cavity_temp"))
    if -1 in fields:
        parsed["unparsed_tail_hex"] = bytes_to_hex(fields[-1][-1])
    return parsed


def firmware_update_status(status: dict[str, Any]) -> str | None:
    """Name the update status from merged reports, for older and newer devices."""

    newer = status.get("firmware_update_code")
    if newer is not None:
        return _optional_lookup(FIRMWARE_UPDATE_STATES, newer)
    older = _optional_lookup(FIRMWARE_UPDATE_STATES, status.get("older_firmware_update_code"))
    progress = status.get("firmware_update_progress")
    # An older device doesn't say that it is installing. Its progress does.
    if not progress or older in FIRMWARE_UPDATE_NOT_RUNNING:
        return older
    return "awaiting_restart" if progress == 100 else "installing"


def discard_stale_update_details(previous: dict[str, Any], report: dict[str, Any]) -> None:
    """Expire cached details before merging a partial appliance report."""

    def phase(data: dict[str, Any]) -> str | None:
        # Compare explicit phases. Progress alone can imply installation on
        # older devices, even as they repeat the same downloaded code.
        code = data.get("firmware_update_code")
        if code is None:
            code = data.get("older_firmware_update_code")
        return _optional_lookup(FIRMWARE_UPDATE_STATES, code)

    before, after = phase(previous), phase(report)
    version = report.get("firmware_update_version")
    old_version = previous.get("firmware_update_version")
    changed_version = version is not None and old_version is not None and version != old_version
    changed_phase = before is not None and after is not None and after != before
    if after in {"up_to_date", "checking", "unknown"}:
        # Even a final report can repeat the completed update's metadata.
        previous.pop("firmware_update_version", None)
        report["firmware_update_version"] = None
    elif changed_phase and (
        after == "available"
        or (
            before in {"failed", "restarting", "awaiting_restart"}
            and after in {"downloading", "downloaded", "installing"}
        )
    ):
        previous.pop("firmware_update_version", None)
    if changed_phase or changed_version or after in FIRMWARE_UPDATE_NOT_RUNNING:
        previous.pop("firmware_update_progress", None)
    if after in FIRMWARE_UPDATE_NOT_RUNNING:
        report["firmware_update_progress"] = None
    if report.get("firmware_update_code") is None and after is not None:
        # Only the older field came, so it replaces what the newer one said. Progress
        # means installing on an older device, so the newer status's can't carry over.
        if previous.pop("firmware_update_code", None) is not None:
            previous.pop("firmware_update_progress", None)


def _hardware_error_codes(fields: dict[int, list[bytes]]) -> list[int] | None:
    """List the numbers of the faults that are set, or None if none were reported."""

    faults = _u64(_last(fields, 33))
    if faults is None:
        faults = _u32(_last(fields, 11))
    if faults is None:
        return None
    return [bit for bit in range(64) if faults >> bit & 1]


def parse_appliance_status_payload(payload: bytes) -> dict[str, Any]:
    """Parse the hub-level fields from an INCOMING_APPLIANCE_STATUS message."""

    fields = parse_tlv(payload)
    charging_value = _u8(_last(fields, 2))
    parsed: dict[str, Any] = {
        "kind": "appliance_status",
        "battery_level": _u8(_last(fields, 1)),
        "is_charging": charging_value == 1 if charging_value is not None else None,
        "cloud_connection_status": _optional_lookup(CLOUD_CONNECTION_STATES, _u8(_last(fields, 4))),
        "temperature_unit": _optional_lookup(TEMPERATURE_UNITS, _u8(_last(fields, 6))),
        "display_name": _text(_last(fields, 7)),
        "display_content": _optional_lookup(DISPLAY_CONTENT, _u8(_last(fields, 22))),
        "wifi_signal_strength": _i32(_last(fields, 10)),
        "wifi_connection_status": _optional_lookup(WIFI_CONNECTION_STATES, _u8(_last(fields, 15))),
        "device_state": _optional_lookup(DEVICE_STATES, _u8(_last(fields, 17))),
        "software_version": _text(_last(fields, 19)),
        "fuel_level": _optional_lookup(FUEL_LEVELS, _u8(_last(fields, 20))),
        "fuel_percent": _u8(_last(fields, 27)),
        "hardware_version": _text(_last(fields, 14)),
        "hardware_error_codes": _hardware_error_codes(fields),
        "firmware_update_code": _u8(_last(fields, 36)),
        "older_firmware_update_code": _u8(_last(fields, 5)),
        "firmware_update_progress": _u8(_last(fields, 24)),
        "firmware_update_version": _text(_last(fields, 25)),
    }
    if -1 in fields:
        parsed["unparsed_tail_hex"] = bytes_to_hex(fields[-1][-1])
    return parsed


def parse_error_payload(payload: bytes) -> dict[str, Any]:
    fields = parse_tlv(payload)

    error_type_value = None
    if fields.get(0):
        error_type_value = fields[0][-1][0] if fields[0][-1] else None
    software_version = None
    if fields.get(1):
        try:
            software_version = fields[1][-1].decode("utf-8")
        except UnicodeDecodeError:
            software_version = None

    return {
        "kind": "error",
        "error_type_value": error_type_value,
        "error_type": _lookup(ERROR_TYPES, error_type_value),
        "appliance_software_version": software_version,
        "unparsed_tail_hex": bytes_to_hex(fields[-1][-1]) if -1 in fields else "",
    }


def parse_envelope(payload: bytes) -> EncryptionEnvelope | None:
    if len(payload) < 8:
        return None
    if payload[0] != 0xAB:
        return None
    body_length = int.from_bytes(payload[4:6], "little")
    body_start = 6
    body_end = body_start + body_length
    footer_end = body_end + 2
    if len(payload) < footer_end:
        return None

    body = payload[body_start:body_end]
    footer_crc = payload[body_end]
    calculated_crc = crc8(payload[1:body_end])
    plain_candidate = None
    if payload[0] == 0xAB and payload[1] == 0 and payload[2] == 0 and payload[3] == 0:
        plain_candidate = parse_appliance_payload(body)

    return EncryptionEnvelope(
        header_byte=payload[0],
        message_count=payload[1],
        verification_code=payload[2],
        message_type=payload[3],
        body_length=body_length,
        body_hex=bytes_to_hex(body),
        footer_crc8=footer_crc,
        calculated_crc8=calculated_crc,
        crc_ok=footer_crc == calculated_crc,
        tail_byte=payload[body_end + 1],
        body_plain_candidate=plain_candidate,
        extra_hex=bytes_to_hex(payload[footer_end:]),
    )


def parse_transport_frame(data: bytes) -> TransportFrame | None:
    if len(data) < 6:
        return None

    sequence = int.from_bytes(data[0:4], "little")
    length = int.from_bytes(data[4:6], "little")
    payload = data[6 : 6 + length]
    extra = data[6 + length :]
    return TransportFrame(
        sequence=sequence,
        length=length,
        length_ok=len(payload) == length,
        envelope=parse_envelope(payload),
        payload_hex=bytes_to_hex(payload),
        extra_hex=bytes_to_hex(extra),
    )


def decode_hex_frame(text: str) -> dict[str, Any]:
    data = hex_to_bytes(text)
    transport = parse_transport_frame(data)
    if transport is not None and transport.envelope is not None:
        return asdict(transport)
    envelope = parse_envelope(data)
    if envelope is not None:
        return {"envelope": asdict(envelope)}
    return {"raw_hex": bytes_to_hex(data), "length": len(data)}
