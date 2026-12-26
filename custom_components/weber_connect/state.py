"""Normalize local and cloud Weber status into one entity-friendly model."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from .const import MAX_PROBE_SLOTS, PROBE_TARGET_FIELDS
from .saber_frames import firmware_update_status

ACTIVE_SESSION_STATES = {"PRIMED", "READY", "ACTIVE", "PAUSED", "ACTIVE_FIXED", "PREHEAT"}
ACTIVE_COOK_MODES = {
    "grill",
    "smoke_boost",
    "preheat",
    "indirect",
    "custom",
    "simple",
    "manual",
    "sear",
    "steam",
    "warm",
    "pizza",
}
STOPPED_DEVICE_STATES = {"idle", "shutting_down", "off"}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _percent(value: Any) -> int | None:
    if type(value) is int and 0 <= value <= 100:
        return value
    return None


def _number(value: Any) -> int | float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value
    return None


def _intensity(value: Any) -> int | None:
    if type(value) is int and 1 <= value <= 10:
        return value
    return None


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def normalize_state(
    status: dict[str, Any] | None,
    *,
    source: str,
    connected: bool,
    last_successful_update: str | None = None,
) -> dict[str, Any]:
    """Return capability-driven appliance telemetry in an entity-friendly shape."""

    raw = status or {}
    stopped = raw.get("device_state") in STOPPED_DEVICE_STATES

    # Show what the device displays in its own unit. Use the raw sensor reading
    # only if the device sends nothing meant for display.
    grill_temp = next(
        (
            value
            for key in (
                f"{raw.get('temperature_unit')}_display_cavity_temp_c",
                "display_cavity_temp_c",
                "actual_cavity_temp_c",
            )
            if (value := raw.get(key)) is not None
        ),
        None,
    )

    # Only a cleaning that is counting down has a time. Preheating for one doesn't.
    grill_session = raw.get("grill_session")
    cleaning_time = (
        grill_session.get("time_remaining_s")
        if raw.get("cook_mode") == "clean"
        and isinstance(grill_session, dict)
        and grill_session.get("state") in {"ACTIVE", "ACTIVE_FIXED"}
        else None
    )
    hardware_errors = raw.get("hardware_error_codes")
    # Reports are merged, so an earlier update's progress and version can still be here.
    update_status = firmware_update_status(raw)
    update_moving = update_status in {"downloading", "installing"}
    update_pending = update_status not in {None, "unknown", "up_to_date", "checking"}

    state: dict[str, Any] = {
        "updated_at": _utc_now(),
        "connected": connected,
        "reading_status": "receiving"
        if connected
        else ("connection_lost" if last_successful_update else "waiting"),
        "source": source,
        "last_successful_update": last_successful_update,
        "grill_temperature": grill_temp,
        # A grill that reports no cook mode can still repeat its last target.
        "target_grill_temperature": (
            _number(raw.get("target_cavity_temp_c"))
            if not stopped and raw.get("cook_mode_value") != 0
            else None
        ),
        "heating_status": (
            _text(raw.get("heating_status")) if not stopped and raw.get("cook_mode_value") else None
        ),
        "cleaning_time_remaining": cleaning_time,
        "cook_mode": _text(raw.get("cook_mode")),
        "cook_intensity": _intensity(raw.get("simple_intensity")),
        "battery_level": _percent(raw.get("battery_level")),
        "is_charging": raw.get("is_charging") if type(raw.get("is_charging")) is bool else None,
        "wifi_signal_strength": (
            raw.get("wifi_signal_strength")
            if type(raw.get("wifi_signal_strength")) is int
            else None
        ),
        "wifi_connection_status": _text(raw.get("wifi_connection_status")),
        "cloud_connection_status": _text(raw.get("cloud_connection_status")),
        "last_reported_cloud_connection_status": _text(raw.get("cloud_connection_status")),
        "device_state": _text(raw.get("device_state")),
        "fuel_percent": _percent(raw.get("fuel_percent")),
        "fuel_level": _text(raw.get("fuel_level")),
        "display_name": _text(raw.get("display_name")),
        "temperature_unit": _text(raw.get("temperature_unit")),
        "display_content": _text(raw.get("display_content")),
        "software_version": _text(raw.get("software_version")),
        "hardware_version": _text(raw.get("hardware_version")),
        "hardware_error_codes": hardware_errors if isinstance(hardware_errors, list) else None,
        "firmware_update_status": update_status,
        "firmware_update_progress": (
            _percent(raw.get("firmware_update_progress")) if update_moving else None
        ),
        "firmware_update_version": (
            _text(raw.get("firmware_update_version")) if update_pending else None
        ),
    }
    probes = raw.get("probes")
    if not isinstance(probes, list):
        probes = []
    probes_by_number: dict[int, dict[str, Any]] = {}
    for row in probes:
        if not isinstance(row, dict):
            continue
        number = row.get("probe_number")
        if type(number) is int and 1 <= number <= MAX_PROBE_SLOTS:
            probes_by_number.setdefault(number, row)
    state["reported_probe_numbers"] = tuple(sorted(probes_by_number))
    for number in range(1, MAX_PROBE_SLOTS + 1):
        probe = probes_by_number.get(number, {})
        state[f"probe_{number}_temperature"] = probe.get("probe_temp_c")
        for target_key in PROBE_TARGET_FIELDS:
            state[f"probe_{number}_{target_key}"] = (
                _number(probe.get(f"{target_key}_c")) if connected else None
            )
        state[f"probe_{number}_ambient_temperature"] = probe.get("ambient_temp_c")
        state[f"probe_{number}_case_temperature"] = probe.get("case_temp_c")
        state[f"probe_{number}_battery"] = _percent(probe.get("battery_level"))
        state[f"probe_{number}_time_remaining"] = probe.get("time_remaining_s")
        state[f"probe_{number}_time_elapsed"] = probe.get("time_elapsed_s")
        state[f"probe_{number}_prompt_time_remaining"] = probe.get("prompt_time_remaining_s")
        state[f"probe_{number}_prompt_time_elapsed"] = probe.get("prompt_time_elapsed_s")
        state[f"probe_{number}_state"] = probe.get("state")
        state[f"probe_{number}_reading_status"] = (
            state["reading_status"]
            if not connected
            else "reading"
            if probe.get("probe_temp_c") is not None
            else "device_off"
            if raw.get("device_state") == "off"
            else "no_reading"
        )
        state[f"probe_{number}_type"] = probe.get("probe_type")
        state[f"probe_{number}_serial_number"] = probe.get("serial_number")
        state[f"probe_{number}_sku"] = probe.get("sku")

    timed_sessions = raw.get("timed_sessions")
    if not isinstance(timed_sessions, list):
        timed_sessions = []
    timed_by_number: dict[int, dict[str, Any]] = {}
    for row in timed_sessions:
        if not isinstance(row, dict):
            continue
        number = row.get("slot_number")
        if type(number) is int and 1 <= number <= 16:
            timed_by_number.setdefault(number, row)
    state["reported_timed_session_numbers"] = tuple(sorted(timed_by_number))
    for number, row in timed_by_number.items():
        state[f"timed_session_{number}_time_remaining"] = row.get("time_remaining_s")
        state[f"timed_session_{number}_time_elapsed"] = row.get("time_elapsed_s")
        state[f"timed_session_{number}_state"] = row.get("state")

    timers = raw.get("timers")
    if not isinstance(timers, list):
        timers = []
    timers_by_number: dict[int, dict[str, Any]] = {}
    for row in timers:
        if not isinstance(row, dict):
            continue
        number = row.get("slot_number")
        if type(number) is int and 1 <= number <= 16:
            timers_by_number.setdefault(number, row)
    state["reported_timer_numbers"] = tuple(sorted(timers_by_number))
    for number, row in timers_by_number.items():
        state[f"timer_{number}_time_remaining"] = row.get("time_remaining_s")
        state[f"timer_{number}_time_elapsed"] = row.get("time_elapsed_s")
        state[f"timer_{number}_state"] = row.get("state")

    burners = raw.get("burners")
    if not isinstance(burners, list):
        burners = []
    burners_by_number: dict[int, dict[str, Any]] = {}
    for row in burners:
        if not isinstance(row, dict):
            continue
        number = row.get("number")
        if type(number) is int and 1 <= number <= 16:
            burners_by_number.setdefault(number, row)
    state["reported_burner_numbers"] = tuple(sorted(burners_by_number))
    for number, row in burners_by_number.items():
        state[f"burner_{number}_state"] = row.get("state")
        state[f"burner_{number}_type"] = row.get("type")
        state[f"burner_{number}_target_intensity"] = _intensity(row.get("target_intensity"))
        state[f"burner_{number}_actual_intensity"] = _intensity(row.get("actual_intensity"))
        state[f"burner_{number}_flame_sensed"] = (
            row.get("flame_sensed") if type(row.get("flame_sensed")) is bool else None
        )
        state[f"burner_{number}_locked"] = (
            row.get("locked") if type(row.get("locked")) is bool else None
        )

    all_session_states = [
        row.get("state")
        for row in [
            *probes_by_number.values(),
            *timed_by_number.values(),
            *(timers_by_number.values() if state["device_state"] in {None, "unknown"} else ()),
        ]
    ]
    burner_states = [row.get("state") for row in burners_by_number.values()]
    # A pellet grill has no burners and needs no probe session to cook: a SmokeFire
    # holding 350 F in grill mode with a probe plugged in (reported PROBED, which is
    # "inserted", not a session) read "not cooking". The appliance saying it is
    # active in a real cook mode is the answer there. Cleaning is a burn-off, not a
    # cook, and "unknown" is no mode at all.
    holding_a_cook_mode = (
        raw.get("device_state") == "active" and state["cook_mode"] in ACTIVE_COOK_MODES
    )
    if (
        any(value in ACTIVE_SESSION_STATES for value in all_session_states)
        or any(value in {"on", "ignition_requested"} for value in burner_states)
        or holding_a_cook_mode
    ):
        state["cooking"] = True
    elif state["cook_mode"] in ACTIVE_COOK_MODES and state["device_state"] in {None, "unknown"}:
        # Some controllers deliver appliance state after their first cook frame.
        state["cooking"] = None
    elif (
        any(value not in (None, "UNKNOWN") for value in all_session_states)
        or any(value not in (None, "unknown") for value in burner_states)
        or state["cook_mode"] not in (None, "unknown")
        or (state["cook_mode"] == "unknown" and stopped)
    ):
        state["cooking"] = False
    else:
        state["cooking"] = None
    return state
