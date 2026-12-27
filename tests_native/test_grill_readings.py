"""Readings only a grill reports: heating, cleaning, faults and firmware updates."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.weber_connect import weber_cloud_socket as socket
from custom_components.weber_connect.binary_sensor import (
    WeberHardwareProblemBinarySensor,
)
from custom_components.weber_connect.binary_sensor import (
    async_setup_entry as async_setup_binary_sensor_entry,
)
from custom_components.weber_connect.options import WeberOptions
from custom_components.weber_connect.saber_frames import (
    parse_appliance_status_payload,
    parse_cook_session_status_payload,
)
from custom_components.weber_connect.sensor import (
    DYNAMIC_HUB_SENSORS,
    FIRMWARE_UPDATE_OPTIONS,
    HEATING_STATUS_OPTIONS,
)
from custom_components.weber_connect.state import normalize_state
from tests_native.test_cloud_socket import (
    APPLIANCE_ID,
    FakeCloudClient,
    FakeConnection,
    FakeHass,
    read_once,
    routed,
    tlv,
)

KEYS = {
    "heating_status",
    "cleaning_time_remaining",
    "firmware_update_status",
    "hardware_error_codes",
}


def cook_state(payload: bytes) -> dict[str, Any]:
    return normalize_state(
        parse_cook_session_status_payload(payload, strict=True), source="cloud", connected=True
    )


def test_a_kitchen_timer_alone_is_not_cooking() -> None:
    state = normalize_state(
        {
            "device_state": "idle",
            "cook_mode": "unknown",
            "cook_mode_value": 0,
            "timers": [{"slot_number": 1, "state": "ACTIVE"}],
        },
        source="cloud",
        connected=True,
    )
    assert state["cooking"] is not True


@pytest.mark.parametrize("power", ["idle", "shutting_down", "off"])
def test_a_stopped_grill_clears_target_and_heating(power: str) -> None:
    state = normalize_state(
        {
            "device_state": power,
            "cook_mode": "grill",
            "cook_mode_value": 1,
            "target_cavity_temp_c": 120,
            "heating_status": "heating",
        },
        source="cloud",
        connected=True,
    )
    assert (state["cooking"], state["target_grill_temperature"], state["heating_status"]) == (
        False,
        None,
        None,
    )


@pytest.mark.parametrize("device_state", [None, "unknown"])
def test_timer_can_indicate_cooking_when_device_state_is_unknown(device_state: str | None) -> None:
    state = normalize_state(
        {"device_state": device_state, "timers": [{"slot_number": 1, "state": "ACTIVE"}]},
        source="cloud",
        connected=True,
    )
    assert state["cooking"] is True


@pytest.mark.parametrize(
    ("field", "row"),
    [
        ("probes", {"probe_number": 1, "state": "ACTIVE", "target_temperature_c": 70}),
        ("timed_sessions", {"slot_number": 1, "state": "ACTIVE"}),
    ],
)
def test_cook_sessions_still_count_and_finished_probe_keeps_target(field, row) -> None:
    raw = {"device_state": "unknown", field: [row]}
    assert normalize_state(raw, source="cloud", connected=True)["cooking"] is True
    if field == "probes":
        row["state"] = "COMPLETE"
        state = normalize_state(raw, source="cloud", connected=True)
        assert state["probe_1_target_temperature"] == 70


def cleaning(state: int, remaining_ms: int) -> bytes:
    """Build the grill's own timed session."""

    return tlv(
        16, tlv(1, b"\x00") + tlv(5, remaining_ms.to_bytes(4, "little")) + tlv(12, bytes([state]))
    )


@pytest.mark.parametrize(
    ("value", "expected"), [(0, "at_temperature"), (1, "heating"), (2, "cooling"), (3, None)]
)
def test_heating_status(value: int, expected: str | None) -> None:
    assert cook_state(tlv(3, b"\x01") + tlv(12, bytes([value])))["heating_status"] == expected


def test_heating_status_clears_when_the_grill_is_not_cooking() -> None:
    assert cook_state(tlv(3, b"\x00") + tlv(12, b"\x00"))["heating_status"] is None
    assert cook_state(tlv(3, b"\x01"))["heating_status"] is None
    # A Hub has no cook mode, so it has nothing to heat.
    assert cook_state(tlv(12, b"\x00"))["heating_status"] is None


@pytest.mark.parametrize(
    ("mode", "session", "expected"),
    [
        (12, 5, 90),  # Counting down.
        (12, 9, 90),  # A fixed time.
        (12, 10, None),  # Preheating, so the countdown hasn't started.
        (12, 7, None),
        (1, 5, None),  # Not cleaning.
    ],
)
def test_cleaning_time_remaining(mode: int, session: int, expected: int | None) -> None:
    state = cook_state(tlv(3, bytes([mode])) + cleaning(session, 90_000))
    assert state["cleaning_time_remaining"] == expected


def test_damaged_cleaning_session_does_not_hide_the_cook() -> None:
    state = cook_state(tlv(3, b"\x0c") + tlv(16, b"\x01"))
    assert state["cook_mode"] == "clean"
    assert state["cleaning_time_remaining"] is None


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (b"", None),
        (tlv(11, bytes(4)), []),
        (tlv(11, (0b101).to_bytes(4, "little")), [0, 2]),
        (tlv(33, (1 << 40).to_bytes(8, "little")), [40]),
        # A newer device can send both. The wider one wins, as in the Weber app.
        (tlv(11, b"\x01\x00\x00\x00") + tlv(33, bytes(8)), []),
        (tlv(33, b"\x01"), None),
    ],
)
def test_hardware_error_codes(payload: bytes, expected: list[int] | None) -> None:
    assert parse_appliance_status_payload(payload)["hardware_error_codes"] == expected


def update_state(status: dict[str, Any]) -> dict[str, Any]:
    return normalize_state(status, source="cloud", connected=True)


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (b"", None),
        (tlv(5, b"\x01"), "up_to_date"),
        (tlv(5, b"\x63"), "unknown"),
        # The older status doesn't say when an update is being installed. Progress does.
        (tlv(5, b"\x03") + tlv(24, b"\x00"), "downloaded"),
        (tlv(5, b"\x03") + tlv(24, b"\x32"), "installing"),
        (tlv(5, b"\x03") + tlv(24, b"\x64"), "awaiting_restart"),
        (tlv(24, b"\x32"), "installing"),
        (tlv(24, b"\x00"), None),
        # Unless the update has ended.
        (tlv(5, b"\x01") + tlv(24, b"\x64"), "up_to_date"),
        (tlv(5, b"\x08") + tlv(24, b"\x32"), "failed"),
        # The newer status is used as it is.
        (tlv(5, b"\x01") + tlv(36, b"\x04") + tlv(24, b"\x32"), "downloading"),
        *((tlv(36, bytes([code])), "failed") for code in (5, 6, 7, 8, 9, 10, 11, 12)),
        *(
            (tlv(36, bytes([code])), status)
            for code, status in {
                0: "unknown",
                2: "available",
                3: "downloaded",
                13: "checking",
                14: "installing",
                15: "awaiting_restart",
                16: "restarting",
            }.items()
        ),
    ],
)
def test_firmware_update_status(payload: bytes, expected: str | None) -> None:
    status = update_state(parse_appliance_status_payload(payload))["firmware_update_status"]
    assert status == expected
    assert status is None or status in FIRMWARE_UPDATE_OPTIONS


async def read_states(*reports: bytes) -> list[dict[str, Any]]:
    """Read the state after each of a series of device reports."""

    connection = FakeConnection(
        [frame for report in reports for frame in (routed(0x83, report), routed(0x80))]
    )
    session = socket.WeberCloudSession(
        FakeHass(),  # type: ignore[arg-type]
        FakeCloudClient(),
        APPLIANCE_ID,
        timeout=0.1,
        subscribe_delay=0,
    )
    with patch.object(socket, "connect", AsyncMock(return_value=connection)):
        return [update_state(await read_once(session)) for _ in reports]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reports", "expected"),
    [
        # Progress on its own doesn't replace a newer device's status.
        (
            [tlv(36, b"\x04"), tlv(24, b"\x32"), tlv(24, b"\x64")],
            [("downloading", None), ("downloading", 50), ("downloading", 100)],
        ),
        # An older device's status and progress count together, in either order.
        (
            [tlv(5, b"\x03"), tlv(24, b"\x32"), tlv(5, b"\x03"), tlv(24, b"\x64")],
            [
                ("downloaded", None),
                ("installing", 50),
                ("installing", 50),
                ("awaiting_restart", None),
            ],
        ),
        # A finished update's progress doesn't carry over to the next one.
        (
            [tlv(5, b"\x03") + tlv(24, b"\x64"), tlv(5, b"\x01"), tlv(5, b"\x02")],
            [("awaiting_restart", None), ("up_to_date", None), ("available", None)],
        ),
        # A device that goes back to the older field is believed, without the newer
        # field's progress. A report that says nothing about updates changes nothing.
        (
            [
                tlv(36, b"\x04") + tlv(24, b"\x28"),
                tlv(5, b"\x03"),
                tlv(1, b"\x32"),
                tlv(24, b"\x32"),
                tlv(5, b"\x01"),
                tlv(36, b"\x0e") + tlv(5, b"\x01"),
            ],
            [
                ("downloading", 40),
                ("downloaded", None),
                ("downloaded", None),
                ("installing", 50),
                ("up_to_date", None),
                ("installing", None),
            ],
        ),
        # The same phase in both fields still drops the newer field's progress.
        (
            [tlv(36, b"\x04") + tlv(24, b"\x28"), tlv(5, b"\x04")],
            [("downloading", 40), ("downloading", None)],
        ),
    ],
)
async def test_firmware_update_across_partial_reports(
    reports: list[bytes], expected: list[tuple[str, int | None]]
) -> None:
    assert [
        (state["firmware_update_status"], state["firmware_update_progress"])
        for state in await read_states(*reports)
    ] == expected


@pytest.mark.asyncio
async def test_partial_appliance_reports_keep_and_clear_grill_readings() -> None:
    states = await read_states(
        tlv(11, b"\x02\x00\x00\x00") + tlv(36, b"\x04") + tlv(25, b"2.1.0"),
        tlv(1, bytes([64])),  # Says nothing about faults or updates.
        tlv(11, bytes(4)) + tlv(36, b"\x01"),
    )

    assert [state["hardware_error_codes"] for state in states] == [[1], [1], []]
    assert [state["firmware_update_status"] for state in states] == [
        "downloading",
        "downloading",
        "up_to_date",
    ]
    assert states[1]["firmware_update_version"] == "2.1.0"


@pytest.mark.parametrize(
    ("code", "progress", "version"),
    [
        (4, 40, "2.1.0"),  # Downloading.
        (14, 40, "2.1.0"),  # Installing.
        (2, None, "2.1.0"),  # Available.
        (15, None, "2.1.0"),  # Waiting for a restart.
        (5, None, "2.1.0"),  # Failed.
        (1, None, None),  # Up to date.
        (13, None, None),  # Checking.
        (0, None, None),
    ],
)
def test_progress_and_version_show_only_while_they_apply(
    code: int, progress: int | None, version: str | None
) -> None:
    state = update_state(
        parse_appliance_status_payload(
            tlv(36, bytes([code])) + tlv(24, bytes([40])) + tlv(25, b"2.1.0")
        )
    )
    assert state["firmware_update_progress"] == progress
    assert state["firmware_update_version"] == version


def test_a_hub_without_these_readings_reports_none() -> None:
    state = cook_state(b"")
    assert {key: state[key] for key in KEYS} == dict.fromkeys(KEYS)


def test_grill_sensors_describe_what_the_grill_reports() -> None:
    sensors = {description.key: description for description in DYNAMIC_HUB_SENSORS}
    assert sensors["heating_status"].options == HEATING_STATUS_OPTIONS
    assert sensors["cleaning_time_remaining"].native_unit_of_measurement == "s"
    update = sensors["firmware_update_status"]
    assert update.attributes_fn is not None
    assert update.attributes_fn(
        {"firmware_update_progress": 40, "firmware_update_version": "2.1.0"}
    ) == {"progress": 40, "new_version": "2.1.0"}


@pytest.mark.asyncio
async def test_hardware_problem_appears_only_when_the_device_reports_faults() -> None:
    coordinator = SimpleNamespace(
        data={},
        options=WeberOptions(),
        last_update_success=True,
        async_add_listener=MagicMock(return_value=MagicMock()),
    )
    entry = SimpleNamespace(
        runtime_data=SimpleNamespace(coordinator=coordinator),
        unique_id="hub",
        entry_id="entry",
        title="Grill",
        data={"address": "AA:BB:CC:DD:EE:FF"},
        async_on_unload=MagicMock(),
    )
    entities: list[Any] = []
    await async_setup_binary_sensor_entry(MagicMock(), entry, entities.extend)
    assert not any(isinstance(item, WeberHardwareProblemBinarySensor) for item in entities)

    coordinator.data["hardware_error_codes"] = []
    listener = coordinator.async_add_listener.call_args.args[0]
    listener()
    listener()
    (problem,) = [item for item in entities if isinstance(item, WeberHardwareProblemBinarySensor)]
    assert problem.is_on is False

    coordinator.data["hardware_error_codes"] = [3, 40]
    assert problem.is_on is True
    assert problem.extra_state_attributes == {"error_codes": [3, 40]}

    coordinator.data["hardware_error_codes"] = None
    assert problem.is_on is None


@pytest.mark.parametrize("tag", [5, 36])
@pytest.mark.parametrize("end", [1, 13, 5, 16])
async def test_new_update_never_reuses_a_previous_version(tag, end):
    states = await read_states(
        tlv(tag, b"\x04") + tlv(25, b"A") + tlv(24, b"\x28"),
        tlv(1, b"\x32"),
        tlv(tag, bytes([end])),
        tlv(tag, b"\x02"),
        tlv(1, b"\x33"),
        tlv(25, b"B"),
        tlv(tag, b"\x04"),
    )
    assert states[1]["firmware_update_version"] == "A"
    assert states[1]["firmware_update_progress"] == 40
    assert [s["firmware_update_version"] for s in states[3:]] == [None, None, "B", "B"]
    assert all(s["firmware_update_progress"] is None for s in states[2:])


@pytest.mark.parametrize("middle", [[], [tlv(36, b"\x03"), tlv(1, b"\x44")]])
async def test_progress_belongs_only_to_its_update_and_phase(middle):
    states = await read_states(
        tlv(36, b"\x04") + tlv(25, b"A") + tlv(24, b"\x28"),
        *middle,
        tlv(36, b"\x0e"),
        tlv(24, b"\x15"),
        tlv(1, b"\x40"),
        tlv(36, b"\x0e"),
        tlv(25, b"B"),
        tlv(36, b"\x04") + tlv(24, b"\x05"),
    )
    assert [s["firmware_update_progress"] for s in states[-6:]] == [None, 21, 21, 21, None, 5]
    assert [s["firmware_update_version"] for s in states[-6:]] == ["A"] * 4 + ["B", "B"]


async def test_partial_update_details_can_arrive_in_either_order():
    states = await read_states(
        tlv(24, b"\x21"),
        tlv(5, b"\x03"),
        tlv(25, b"A"),
        tlv(36, b"\x0f"),
        tlv(36, b"\x10"),
        tlv(36, b"\x04"),
        tlv(36, b"\x01") + tlv(25, b"A") + tlv(24, b"\x64"),
        tlv(36, b"\x02"),
    )
    assert [s["firmware_update_progress"] for s in states[:3]] == [33] * 3
    assert [s["firmware_update_version"] for s in states[2:]] == ["A"] * 3 + [None] * 3
    assert all(s["firmware_update_progress"] is None for s in states[3:])


@pytest.mark.parametrize("strict", [False, True])
def test_truncated_cleaning_session_discards_only_its_time(strict):
    parts = [
        tlv(1, b"\0"),
        tlv(12, b"\x05"),
        tlv(5, (600_000).to_bytes(4, "little")),
        tlv(6, (9000).to_bytes(4, "little")),
    ]
    payload = tlv(3, b"\x0c") + tlv(13, (850).to_bytes(2, "little"))
    session = b"".join(parts)
    for index, part in enumerate(parts):
        for cut in range(1, len(part)):
            torn = b"".join(parts[:index]) + part[:cut]
            raw = parse_cook_session_status_payload(payload + tlv(16, torn), strict=strict)
            state = update_state(raw)
            assert state["cleaning_time_remaining"] is None
            assert (state["cook_mode"], state["grill_temperature"]) == ("clean", 85)
            assert raw.get("control_evidence_valid", True)
    assert cook_state(payload + tlv(16, session))["cleaning_time_remaining"] == 600
    for extra in (tlv(6, b"\x01"), parts[2], tlv(12, b"\x05\x05")):
        assert cook_state(payload + tlv(16, session + extra))["cleaning_time_remaining"] is None
    assert cook_state(payload + tlv(16, session) * 2)["cleaning_time_remaining"] is None
