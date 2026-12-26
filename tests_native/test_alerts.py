"""Alerts that a device pushes, from the message through to the Home Assistant event."""

from __future__ import annotations

import asyncio
import struct
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.weber_connect import weber_cloud_socket
from custom_components.weber_connect.alerts import Alert, parse_alert
from custom_components.weber_connect.const import (
    CONF_APPLIANCE_ID,
    CONF_CLOUD_PASSWORD,
    CONF_COMPANION_ID,
    CONF_MESSAGE_VERSION,
    DOMAIN,
)
from custom_components.weber_connect.weber_cloud_socket import (
    decode_routed_message,
    encode_routed_message,
)
from tests_native.test_cloud_recovery_e2e import (
    _connected_status,
    _probe_report,
    _ScriptedCloudClient,
    _ScriptedConnection,
)
from tests_native.test_cloud_socket import (
    APPLIANCE_ID,
    DEVICE_ID,
    FakeCloudClient,
    FakeHass,
    routed_version,
    tlv,
)

MODULE = "custom_components.weber_connect"
ADDRESS = "AA:BB:CC:DD:EE:FF"
PROBE, TIMED, TIMER = 1, 2, 3


@pytest.mark.parametrize("version", [10, 11])
@pytest.mark.parametrize(
    "payload", [b"\x05\x02\x01\x00", b"\x06\x02\x03\x00", b"\x07\x02\x01\x00", b"\x09\x02\x01\x00"]
)
def test_session_fragments_cannot_fire(version: int, payload: bytes) -> None:
    assert parse_alert(payload, version) is None


def test_timer_alert_slot_is_bounded() -> None:
    assert parse_alert(tlv(6, bytes([TIMER, 255, 9]) + bytes(4)), 10) is None


@pytest.mark.parametrize("version", [10, 11])
@pytest.mark.parametrize("tag", [5, 6, 7, 9])
def test_each_shorter_session_alert_is_ignored(version: int, tag: int) -> None:
    size = {5: (24, 27), 6: (7, 7), 7: (20, 23), 9: (25, 28)}[tag][version - 10]
    kind = TIMER if tag == 6 else PROBE
    value = bytes([kind, 0]) + bytes(size - 2)
    assert parse_alert(tlv(tag, value), version) is not None
    for length in range(size):
        assert parse_alert(tlv(tag, value[:length]), version) is None


@pytest.mark.parametrize("tag", [5, 7, 9])
def test_program_alert_cannot_name_a_plain_timer(tag: int) -> None:
    size = {5: 24, 7: 20, 9: 25}[tag]
    assert parse_alert(tlv(tag, bytes([TIMER, 0]) + bytes(size - 2)), 10) is None


@pytest.mark.parametrize("version", [10, 11])
def test_duration_alert_uses_its_own_kind_and_slot(version: int) -> None:
    def alert(kind: int, slot: int) -> Alert | None:
        return parse_alert(tlv(6, bytes([kind, slot]) + bytes(5)), version)

    assert alert(TIMED, 0) == Alert("cook_finished", {})
    assert alert(TIMER, 3) == Alert("timer_finished", {"timer_number": 4})
    assert alert(TIMER, 4) is None
    assert alert(PROBE, 0) is None
    assert alert(0, 0) is None


def test_unknown_alert_layout_is_not_guessed() -> None:
    assert parse_alert(tlv(5, bytes([PROBE, 0]) + bytes(30)), 12) is None


def session(kind: int, slot: int, version: int = 10) -> bytes:
    """The start of a session alert: type, slot, session, plan and program."""

    plan = struct.pack("<I" if version >= 11 else "<B", 1)
    return bytes([kind, slot, 9]) + plan + bytes(16)


@pytest.mark.parametrize("version", [10, 11])
@pytest.mark.parametrize(
    ("tag", "tail"),
    [(5, struct.pack("<hh", 933, 1200)), (9, struct.pack("<Bhh", 3, 933, 934))],
)
def test_a_finished_probe_cook_names_its_probe(version: int, tag: int, tail: bytes) -> None:
    payload = tlv(tag, session(PROBE, 1, version) + tail)
    assert parse_alert(payload, version) == Alert("cook_finished", {"probe_number": 2})


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (tlv(7, session(PROBE, 0)), Alert("probe_disconnected", {"probe_number": 1})),
        (tlv(6, bytes([TIMED, 0, 9]) + bytes(4)), Alert("cook_finished", {})),
        (tlv(6, bytes([TIMER, 1, 9]) + bytes(4)), Alert("timer_finished", {"timer_number": 2})),
        (tlv(3, struct.pack("<h", 1200)), Alert("grill_temperature_reached", {})),
        (tlv(1, b"\x85"), Alert("device_error", {"error_code": 133})),
        # The number of wired probes can come first. It isn't an alert.
        (tlv(64, b"\x04") + tlv(1, b"\x02"), Alert("device_error", {"error_code": 2})),
        # One message is one alert, as in the Weber app.
        (
            tlv(7, session(PROBE, 0)) + tlv(1, b"\x02"),
            Alert("probe_disconnected", {"probe_number": 1}),
        ),
    ],
)
def test_each_alert_is_named(payload: bytes, expected: Alert) -> None:
    assert parse_alert(payload, 10) == expected


@pytest.mark.parametrize(
    "payload",
    [
        b"",
        b"\x01",
        tlv(1, b""),
        tlv(3, b"\x01"),
        tlv(4, b""),  # Shutdown complete
        tlv(2, b"\x01"),  # Warning
        tlv(7, b"\x01"),
        tlv(7, session(TIMED, 0)),
        tlv(5, session(0, 0) + bytes(4)),
        tlv(5, session(PROBE, 16) + bytes(4)),
        tlv(1, b"\x02") + b"\x07\x20",
    ],
)
def test_an_alert_without_a_clear_meaning_is_ignored(payload: bytes) -> None:
    assert parse_alert(payload, 10) is None


def test_the_older_alert_layout_is_not_guessed() -> None:
    assert parse_alert(tlv(1, b"\x02"), 9) is None


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_alerts_become_events_once_each(hass) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Connect Smart Grilling Hub",
        unique_id=ADDRESS,
        data={
            "address": ADDRESS,
            CONF_COMPANION_ID: DEVICE_ID,
            CONF_CLOUD_PASSWORD: "test-password",
            CONF_APPLIANCE_ID: APPLIANCE_ID,
            CONF_MESSAGE_VERSION: 10,
        },
    )
    entry.add_to_hass(hass)
    relay = _ScriptedConnection([_connected_status(), _probe_report(25)])
    with (
        patch(f"{MODULE}.coordinator.WeberCloudClient", _ScriptedCloudClient),
        patch(f"{MODULE}.weber_cloud_socket.connect", AsyncMock(return_value=relay)),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        entity_id = er.async_get(hass).async_get_entity_id("event", DOMAIN, f"{ADDRESS}_alert")
        assert entity_id is not None
        assert hass.states.get(entity_id).state == "unknown"
        seen: list[tuple[str, int | None]] = []
        changed = asyncio.Event()

        @callback
        def record(event) -> None:
            state = event.data["new_state"]
            if event.data["entity_id"] == entity_id and "event_type" in state.attributes:
                seen.append((state.attributes["event_type"], state.attributes.get("probe_number")))
                changed.set()

        hass.bus.async_listen("state_changed", record)
        removed = routed_version(0x81, 10, tlv(7, session(PROBE, 0)))
        relay.frames.put_nowait(removed)
        relay.frames.put_nowait(removed)
        relay.frames.put_nowait(routed_version(0x81, 10, tlv(4, b"")))
        relay.frames.put_nowait(routed_version(0x81, 10, tlv(5, session(PROBE, 1) + bytes(4))))
        relay.frames.put_nowait(removed)
        relay.frames.put_nowait(routed_version(0x81, 10, tlv(1, b"\x02")))
        async with asyncio.timeout(5):
            while len(seen) < 3:
                await changed.wait()
                changed.clear()
        # The same message again much later is a new alert.
        with patch.object(weber_cloud_socket, "ALERT_REPEAT_SECONDS", 0.0):
            relay.frames.put_nowait(routed_version(0x81, 10, tlv(5, session(PROBE, 1) + bytes(4))))
            async with asyncio.timeout(5):
                await changed.wait()
        assert seen == [
            ("probe_disconnected", 1),
            ("cook_finished", 2),
            ("device_error", None),
            ("cook_finished", 2),
        ]
        session_in_use = entry.runtime_data.coordinator.cloud_session
        assert session_in_use.alert_callback is not None
        assert await hass.config_entries.async_unload(entry.entry_id)
    # Someone can disable the event. An alert then goes nowhere and breaks nothing.
    assert session_in_use.alert_callback is None
    session_in_use._receive_alert(decode_routed_message(removed))


def test_a_flood_of_alerts_is_passed_on_without_keeping_them_all() -> None:
    session = weber_cloud_socket.WeberCloudSession(FakeHass(), FakeCloudClient(), APPLIANCE_ID)
    seen: list[Alert] = []
    session.alert_callback = seen.append
    clock = SimpleNamespace(now=100.0)
    limit, repeat = weber_cloud_socket.MAX_RECENT_ALERTS, weber_cloud_socket.ALERT_REPEAT_SECONDS

    def receive(sequence: int, payload: bytes = tlv(1, b"\x02")) -> int:
        """Return how many alerts this one passed on."""
        before = len(seen)
        session._receive_alert(
            decode_routed_message(
                encode_routed_message(
                    APPLIANCE_ID, DEVICE_ID, sequence, 0x81, payload, message_version=10
                )
            )
        )
        return len(seen) - before

    with patch.object(weber_cloud_socket, "time", SimpleNamespace(monotonic=lambda: clock.now)):
        # Alerts that aren't used take no room.
        assert not any(receive(sequence, tlv(4, b"")) for sequence in range(1000))
        assert not session._recent_alerts

        assert all(receive(sequence) for sequence in range(4 * limit))
        assert len(session._recent_alerts) == limit
        newest = 4 * limit - 1
        assert not receive(newest)
        # The oldest kept alert is recognized, which makes it the newest.
        assert not receive(3 * limit)
        assert receive(4 * limit)
        assert not receive(3 * limit)
        assert receive(3 * limit + 1)

        # Each repeat starts the wait again. A quiet minute ends it.
        clock.now += repeat - 1
        assert not receive(newest)
        clock.now += repeat - 1
        assert not receive(newest)
        assert len(session._recent_alerts) == 1
        clock.now += repeat
        assert receive(newest)
