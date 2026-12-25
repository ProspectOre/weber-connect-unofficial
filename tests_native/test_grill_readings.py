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


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (b"", None),
        (tlv(5, b"\x01"), "up_to_date"),
        (tlv(5, b"\x63"), "unknown"),
        (tlv(5, b"\x01") + tlv(24, b"\x00"), "up_to_date"),
        # The older status doesn't say when an update is being installed. Progress does.
        (tlv(5, b"\x03") + tlv(24, b"\x32"), "installing"),
        (tlv(5, b"\x03") + tlv(24, b"\x64"), "awaiting_restart"),
        (tlv(24, b"\x32"), "installing"),  # Progress can come on its own.
        (tlv(24, b"\x00"), None),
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
    status = parse_appliance_status_payload(payload)["firmware_update_status"]
    assert status == expected
    assert status is None or status in FIRMWARE_UPDATE_OPTIONS


@pytest.mark.asyncio
async def test_partial_appliance_reports_keep_and_clear_grill_readings() -> None:
    connection = FakeConnection(
        [
            routed(0x83, tlv(11, b"\x02\x00\x00\x00") + tlv(36, b"\x04") + tlv(25, b"2.1.0")),
            routed(0x80),
            routed(0x83, tlv(1, bytes([64]))),  # Says nothing about faults or updates.
            routed(0x80),
            routed(0x83, tlv(11, bytes(4)) + tlv(36, b"\x01")),
            routed(0x80),
        ]
    )
    session = socket.WeberCloudSession(
        FakeHass(),  # type: ignore[arg-type]
        FakeCloudClient(),
        APPLIANCE_ID,
        timeout=0.1,
        subscribe_delay=0,
    )
    with patch.object(socket, "connect", AsyncMock(return_value=connection)):
        states = [
            normalize_state(await read_once(session), source="cloud", connected=True)
            for _ in range(3)
        ]

    assert [state["hardware_error_codes"] for state in states] == [[1], [1], []]
    assert [state["firmware_update_status"] for state in states] == [
        "downloading",
        "downloading",
        "up_to_date",
    ]
    assert states[1]["firmware_update_version"] == "2.1.0"


@pytest.mark.parametrize(
    ("status", "progress", "version"),
    [
        ("downloading", 40, "2.1.0"),
        ("installing", 40, "2.1.0"),
        ("available", None, "2.1.0"),
        ("awaiting_restart", None, "2.1.0"),
        ("failed", None, "2.1.0"),
        # The device can leave out both once it is done, so the old ones are still known.
        ("up_to_date", None, None),
        ("checking", None, None),
        ("unknown", None, None),
        (None, None, None),
    ],
)
def test_finished_update_drops_its_progress_and_version(
    status: str | None, progress: int | None, version: str | None
) -> None:
    state = normalize_state(
        {
            "firmware_update_status": status,
            "firmware_update_progress": 40,
            "firmware_update_version": "2.1.0",
        },
        source="cloud",
        connected=True,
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
