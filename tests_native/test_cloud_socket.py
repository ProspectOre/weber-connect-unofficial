"""Persistent asynchronous companion WebSocket contracts."""

from __future__ import annotations

import asyncio
import ssl
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.weber_connect import weber_cloud_socket as socket
from custom_components.weber_connect.weber_cloud import WeberCloudAuthError, WeberCloudTokenError

DEVICE_ID = "11" * 16
APPLIANCE_ID = "22" * 16


def routed(type_value: int, payload: bytes = b"") -> bytes:
    return socket.encode_routed_message(
        APPLIANCE_ID,
        DEVICE_ID,
        7,
        type_value,
        payload,
    )


def routed_version(type_value: int, version: int, payload: bytes = b"") -> bytes:
    return socket.encode_routed_message(
        APPLIANCE_ID,
        DEVICE_ID,
        7,
        type_value,
        payload,
        message_version=version,
    )


def tlv(tag: int, value: bytes) -> bytes:
    return bytes([tag, len(value)]) + value


class FakeHass:
    async def async_add_executor_job(self, target: object, *args: object) -> object:
        return target(*args)  # type: ignore[operator]


class FakeCloudClient:
    def __init__(self) -> None:
        self.config = SimpleNamespace(device_id=DEVICE_ID)
        self.messaging_host = "messaging.example"
        self.user_agent = "test-agent"
        self.wake_calls: list[str] = []
        self.token_calls = 0
        self.refresh_required = False

    def token(self) -> str:
        self.token_calls += 1
        self.refresh_required = False
        return "token"

    def authenticate(self) -> str:
        return "fresh-token"

    def token_needs_refresh(self) -> bool:
        return self.refresh_required

    def wake_messaging(self, appliance_id: str) -> None:
        self.wake_calls.append(appliance_id)


class FakeConnection:
    def __init__(self, responses: list[object] | None = None) -> None:
        self.responses = list(responses or [])
        self.sent: list[bytes] = []
        self.closed = False

    async def send(self, data: bytes) -> None:
        self.sent.append(data)

    async def recv(self) -> object:
        if self.responses:
            response = self.responses.pop(0)
            if response is None:
                await asyncio.sleep(3600)
            if isinstance(response, Exception):
                raise response
            return response
        await asyncio.sleep(3600)
        raise AssertionError("unreachable")

    async def close(self) -> None:
        self.closed = True


def assert_telemetry_requests(connection: FakeConnection) -> list[int]:
    """Check the product contract independently of the production allowlist."""

    messages = [socket.decode_routed_message(data) for data in connection.sent]
    assert messages
    assert all(message.type_value in {0x05, 0x07, 0x0E} for message in messages)
    assert all(message.payload == b"" for message in messages)
    assert all(message.source_id == DEVICE_ID for message in messages)
    assert all(message.target_id == APPLIANCE_ID for message in messages)
    return [message.type_value for message in messages]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("saved", "expected"), [(5, 5), (9, 9), (10, 10), (11, 11), (None, 10), (True, 10), (12, 10)]
)
async def test_cloud_status_reads_use_the_saved_controller_version(saved, expected) -> None:
    connection = FakeConnection([routed(0x80), routed(0x80)])
    session = socket.WeberCloudSession(
        FakeHass(), FakeCloudClient(), APPLIANCE_ID, message_version=saved, subscribe_delay=0
    )
    session._connection = connection
    await session.async_request_status()
    await session.async_request_status()
    assert assert_telemetry_requests(connection) == [0x0E, 0x05, 0x07] * 2 + [0x07, 0x05]
    assert {socket.decode_routed_message(frame).message_version for frame in connection.sent} == {
        expected
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [routed(0x87), None], ids=["rejected", "silent"])
async def test_legacy_cloud_version_recovers_v11_entry_on_normal_reconnect(
    reply: bytes | None,
) -> None:
    first = FakeConnection([reply])
    replacement = FakeConnection([routed(0x80)])
    session = socket.WeberCloudSession(
        FakeHass(),
        FakeCloudClient(),
        APPLIANCE_ID,
        message_version=11,
        timeout=0.02,
        subscribe_delay=0,
    )
    errors: list[str] = []
    updates = []

    def received(status: dict) -> None:
        updates.append(status["kind"])
        session._closed = True

    with (
        patch.object(socket, "connect", AsyncMock(side_effect=[first, replacement])),
        patch.object(socket, "RECONNECT_DELAYS", (0.001,)),
    ):
        await asyncio.wait_for(session.async_run(received, errors.append), timeout=2)

    assert len(errors) == 1
    assert updates == ["cook_session_status"]
    assert session.message_version == 10
    for connection, version in [(first, 11), (replacement, 10)]:
        # A silent hub gets the short read set on the next connection.
        quiet = reply is None and connection is replacement
        assert assert_telemetry_requests(connection) == (
            [0x05, 0x07] if quiet else [0x0E, 0x05, 0x07] * 2
        )
        assert {
            socket.decode_routed_message(frame).message_version for frame in connection.sent
        } == {version}
    if reply is None:
        assert session.receive_timeouts[0]["status_message_version"] == 11


@pytest.mark.asyncio
@pytest.mark.parametrize("cook_version", [10, 11], ids=["other-version", "matching-version"])
async def test_cook_report_before_explicit_rejection_keeps_v10_fallback(
    cook_version: int,
) -> None:
    first = FakeConnection([routed_version(0x80, cook_version), routed(0x87)])
    working = FakeConnection([routed_version(0x80, 10)])
    session = socket.WeberCloudSession(
        FakeHass(),
        FakeCloudClient(),
        APPLIANCE_ID,
        message_version=11,
        timeout=0.02,
        subscribe_delay=0,
    )
    updates: list[int] = []

    def received(status: dict) -> None:
        updates.append(status["kind"])
        if len(updates) == 2:
            session._closed = True

    with (
        patch.object(socket, "connect", AsyncMock(side_effect=[first, working])),
        patch.object(socket, "RECONNECT_DELAYS", (0.001,)),
    ):
        await asyncio.wait_for(session.async_run(received, lambda _error: None), timeout=2)

    assert updates == ["cook_session_status", "cook_session_status"]
    assert session.message_version == 10
    assert session._alternate_status_version is None
    for connection, version in [(first, 11), (working, 10)]:
        assert {
            socket.decode_routed_message(frame).message_version for frame in connection.sent
        } == {version}


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [10, 11])
async def test_confirmed_version_stays_selected_after_an_ordinary_timeout(version: int) -> None:
    connection = FakeConnection([routed_version(0x80, version)])
    session = socket.WeberCloudSession(
        FakeHass(),
        FakeCloudClient(),
        APPLIANCE_ID,
        message_version=version,
        timeout=0.02,
        request_timeout=1,
        subscribe_delay=0,
    )
    session._connection = connection

    await session.async_request_status()
    assert session._confirmed_status_version == version

    await session._async_close_connection()
    session._connection = FakeConnection([None])
    with pytest.raises(TimeoutError):
        await session.async_request_status()

    assert session.message_version == version
    assert session._alternate_status_version == (10 if version == 11 else None)


@pytest.mark.asyncio
async def test_silent_unconfirmed_legacy_fallback_keeps_route_to_saved_version() -> None:
    session = socket.WeberCloudSession(
        FakeHass(),
        FakeCloudClient(),
        APPLIANCE_ID,
        message_version=11,
        timeout=0.02,
        request_timeout=1,
        subscribe_delay=0,
    )
    session._connection = FakeConnection([routed(0x87)])
    with pytest.raises(socket.WeberCloudRequestRejected):
        await session.async_request_status()
    assert session.message_version == 10

    await session._async_close_connection()
    session._connection = FakeConnection([None])
    with pytest.raises(TimeoutError):
        await session.async_request_status()

    assert session.message_version == 11
    assert session._alternate_status_version == 10


@pytest.mark.asyncio
async def test_ambiguous_program_rejection_preserves_the_status_version() -> None:
    session = socket.WeberCloudSession(
        FakeHass(), FakeCloudClient(), APPLIANCE_ID, message_version=11, subscribe_delay=0
    )
    session._connection = FakeConnection([routed_version(0x80, 11), routed(0x87), routed(0x87)])
    await session.async_request_status()
    with patch.object(session._probe_targets, "controller_error", return_value=True):
        with pytest.raises(socket.WeberCloudRequestRejected):
            await session.async_request_status()
    assert session.message_version == 11

    with pytest.raises(socket.WeberCloudRequestRejected):
        await session.async_request_status()
    assert session.message_version == 10


@pytest.mark.asyncio
async def test_both_unconfirmed_versions_retry_and_success_keeps_working_version() -> None:
    session = socket.WeberCloudSession(
        FakeHass(), FakeCloudClient(), APPLIANCE_ID, message_version=9, subscribe_delay=0
    )
    for expected_version, reply in [(9, 0x87), (10, 0x87), (9, 0x80), (9, 0x87)]:
        assert session.message_version == expected_version
        frame = routed_version(reply, expected_version) if reply == 0x80 else routed(reply)
        session._connection = FakeConnection([frame])
        if reply == 0x87:
            with pytest.raises(socket.WeberCloudRequestRejected):
                await session.async_request_status()
        else:
            await session.async_request_status()
        await session._async_close_connection()
    assert session.message_version == 9


@pytest.mark.asyncio
@pytest.mark.parametrize("connected", [False, True])
async def test_send_rejects_nontelemetry_commands_before_any_io(connected: bool) -> None:
    connection = FakeConnection()
    session = socket.WeberCloudSession(FakeHass(), FakeCloudClient(), APPLIANCE_ID)
    if connected:
        session._connection = connection
    # Include every wire opcode plus integers the generic codec would truncate
    # into allowed read opcodes. Empty program reads and unknowns all fail.
    rejected = [value for value in range(256) if value not in {0x05, 0x07, 0x0E}]
    rejected.extend([-251, 0x105, 0x107, 0x10E])
    with patch.object(session, "_async_connect", AsyncMock()) as connect:
        for type_value in rejected:
            with pytest.raises(socket.WeberCloudSocketError, match="telemetry requests"):
                await session._async_send(type_value)
        with pytest.raises(socket.WeberCloudSocketError, match="telemetry requests"):
            await session._async_send(0x09, bytes.fromhex("150400d2496b"))
        with pytest.raises(socket.WeberCloudSocketError, match="telemetry requests"):
            await session._async_send(0x0B, b"\x01\x10")
    connect.assert_not_awaited()
    assert connection.sent == []
    assert session._sequence == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("connected", [False, True])
@pytest.mark.parametrize("type_value", [0x05, 0x07, 0x0E])
async def test_send_rejects_payload_on_telemetry_commands(connected: bool, type_value: int) -> None:
    connection = FakeConnection()
    session = socket.WeberCloudSession(FakeHass(), FakeCloudClient(), APPLIANCE_ID)
    if connected:
        session._connection = connection
    with patch.object(session, "_async_connect", AsyncMock()) as connect:
        with pytest.raises(socket.WeberCloudSocketError, match="telemetry requests"):
            await session._async_send(type_value, b"\x00")
    connect.assert_not_awaited()
    assert connection.sent == []
    assert session._sequence == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("type_value", "payload"),
    [
        (5.0, b""),
        (True, b""),
        ("5", b""),
        (None, b""),
        ([], b""),
        (0x05, bytearray()),
        (0x05, memoryview(b"")),
        (0x05, ""),
        (0x05, None),
    ],
)
async def test_send_rejects_wrong_argument_types_before_any_io(
    type_value: object, payload: object
) -> None:
    session = socket.WeberCloudSession(FakeHass(), FakeCloudClient(), APPLIANCE_ID)
    with patch.object(session, "_async_connect", AsyncMock()) as connect:
        with pytest.raises(socket.WeberCloudSocketError, match="telemetry requests"):
            await session._async_send(type_value, payload)  # type: ignore[arg-type]
    connect.assert_not_awaited()
    assert session._sequence == 1


def test_routed_message_round_trip_and_validation() -> None:
    encoded = socket.encode_routed_message(DEVICE_ID, APPLIANCE_ID, 9, 0x80, b"abc")
    decoded = socket.decode_routed_message(encoded)
    assert decoded.source_id == DEVICE_ID
    assert decoded.target_id == APPLIANCE_ID
    assert decoded.sequence == 9
    assert decoded.type_value == 0x80
    assert decoded.payload == b"abc"

    with pytest.raises(ValueError, match="hexadecimal"):
        socket.encode_routed_message("bad", APPLIANCE_ID, 1, 1)
    with pytest.raises(ValueError, match="16 bytes"):
        socket.encode_routed_message("11", APPLIANCE_ID, 1, 1)
    with pytest.raises(socket.WeberCloudSocketError, match="too short"):
        socket.decode_routed_message(b"")

    invalid_version = bytearray(encoded)
    invalid_version[0] = 3
    with pytest.raises(socket.WeberCloudSocketError, match="routing version"):
        socket.decode_routed_message(bytes(invalid_version))
    invalid_route = bytearray(encoded)
    invalid_route[1] = 9
    with pytest.raises(socket.WeberCloudSocketError, match="routing header"):
        socket.decode_routed_message(bytes(invalid_route))
    with pytest.raises(socket.WeberCloudSocketError, match="length mismatch"):
        socket.decode_routed_message(encoded + b"x")


@pytest.mark.asyncio
async def test_first_status_subscribes_once_and_next_status_reuses_socket() -> None:
    connection = FakeConnection([routed(0x80), "ignore", routed(0x80)])
    cloud = FakeCloudClient()
    session = socket.WeberCloudSession(
        FakeHass(),  # type: ignore[arg-type]
        cloud,
        APPLIANCE_ID,
        timeout=0.1,
        subscribe_delay=0,
    )
    with patch.object(socket, "connect", AsyncMock(return_value=connection)) as connect:
        first = await session.async_request_status()
        initial_count = len(connection.sent)
        second = await session.async_request_status()

    assert first["kind"] == "cook_session_status"
    assert second["kind"] == "cook_session_status"
    types = assert_telemetry_requests(connection)
    assert types[:initial_count] == [0x0E, 0x05, 0x07, 0x0E, 0x05, 0x07]
    assert types[initial_count:] == [0x07, 0x05]
    assert cloud.wake_calls == [APPLIANCE_ID]
    connect.assert_awaited_once()
    assert connect.await_args.kwargs["proxy"] is None
    assert isinstance(connect.await_args.kwargs["ssl"], ssl.SSLContext)
    assert session.received_types == [0x80, 0x80]


@pytest.mark.asyncio
async def test_appliance_status_is_merged_into_cook_status() -> None:
    connection = FakeConnection(
        [
            routed(0x83, tlv(1, bytes([64])) + tlv(2, bytes([1]))),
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
        status = await session.async_request_status()

    assert status["kind"] == "cook_session_status"
    assert status["battery_level"] == 64
    assert status["is_charging"] is True
    assert session.received_types == [0x83, 0x80]


@pytest.mark.asyncio
async def test_fuel_counters_only_track_present_appliance_fuel_tlvs() -> None:
    connection = FakeConnection(
        [
            routed(0x80),  # No appliance frame or fuel report.
            routed(0x83, tlv(1, bytes([64]))),  # Partial frame omits fuel.
            routed(0x80),
            routed(0x83, tlv(20, bytes([0]))),  # Explicitly unknown.
            routed(0x80),
            routed(0x80),  # Missing fuel does not repeat cached state.
            routed(0x83, tlv(20, bytes([1]))),  # Full.
            routed(0x83, tlv(20, bytes([5]))),  # Low.
            routed(0x80),
            routed(0x83, tlv(20, b"")),  # Present, but unusable.
            routed(0x80),
            routed(0x80),  # Missing TLV keeps the explicitly invalid value cleared.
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
        statuses = [await session.async_request_status() for _ in range(7)]

    assert "fuel_level" not in statuses[0]
    assert statuses[2]["fuel_level"] == "unknown"
    assert statuses[3]["fuel_level"] == "unknown"
    assert statuses[4]["fuel_level"] == "low"
    assert "fuel_level" not in statuses[5]
    assert "fuel_level" not in statuses[6]
    assert session.fuel_level_reports == 4
    assert session.fuel_level_unknown_reports == 1
    assert session.fuel_level_changes == 2
    assert session.fuel_level_code_counts["0"] == 1
    assert session.fuel_level_code_counts["1"] == 1
    assert session.fuel_level_code_counts["5"] == 1
    assert session.fuel_level_invalid_field_count == 1


@pytest.mark.asyncio
async def test_partial_appliance_status_preserves_cached_hub_telemetry() -> None:
    connection = FakeConnection(
        [
            routed(
                0x83,
                tlv(1, bytes([64]))
                + tlv(2, bytes([1]))
                + tlv(10, (-61).to_bytes(4, "little", signed=True))
                + tlv(15, bytes([2])),
            ),
            routed(0x80),
            routed(0x83, tlv(10, (-52).to_bytes(4, "little", signed=True))),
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
        first = await session.async_request_status()
        second = await session.async_request_status()

    assert first["battery_level"] == 64
    assert first["is_charging"] is True
    assert first["wifi_signal_strength"] == -61
    assert first["wifi_connection_status"] == "connected"
    assert second["battery_level"] == 64
    assert second["is_charging"] is True
    assert second["wifi_signal_strength"] == -52
    assert second["wifi_connection_status"] == "connected"
    assert session.received_types == [0x83, 0x80, 0x83, 0x80]


@pytest.mark.asyncio
async def test_invalid_fuel_tlv_shapes_clear_only_the_reported_fuel_field() -> None:
    connection = FakeConnection(
        [
            routed(0x83, tlv(1, b"\x3c") + tlv(20, b"\x01")),
            routed(0x80),
            routed(0x83, tlv(1, b"\x46") + tlv(20, b"\x00\x01")),
            routed(0x80),
            routed(0x83, tlv(1, b"\x50") + tlv(20, b"\x00") + tlv(20, b"\x05")),
            routed(0x80),
            routed(0x83, tlv(20, b"\x06")),  # Reserved code remains explicit unknown.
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
        valid = await session.async_request_status()
        wrong_width = await session.async_request_status()
        duplicate = await session.async_request_status()
        reserved = await session.async_request_status()

    assert valid["fuel_level"] == "full"
    assert "fuel_level" not in wrong_width
    assert wrong_width["battery_level"] == 70
    assert "fuel_level" not in duplicate
    assert duplicate["battery_level"] == 80
    assert reserved["fuel_level"] == "unknown"
    assert session.fuel_level_reports == 4
    assert session.fuel_level_invalid_field_count == 2
    assert session.fuel_level_unknown_reports == 1
    assert session.fuel_level_changes == 1
    assert session.fuel_level_code_counts == {
        "0": 0,
        "1": 1,
        "2": 0,
        "3": 0,
        "4": 0,
        "5": 0,
        "reserved": 1,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("state_tag,state_value", [(17, 3), (4, 1)])
async def test_offline_appliance_state_clears_old_and_same_frame_fuel(
    state_tag: int, state_value: int
) -> None:
    connection = FakeConnection(
        [
            routed(0x83, tlv(20, b"\x01") + tlv(27, b"\x64")),
            routed(0x80),
            routed(0x83, tlv(state_tag, bytes([state_value])) + tlv(20, b"\x05")),
            routed(0x80),
            routed(0x83, tlv(1, b"\x40")),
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
        await session.async_request_status()
        offline = await session.async_request_status()
        after_offline = await session.async_request_status()

    assert "fuel_level" not in offline
    assert "fuel_percent" not in offline
    assert "fuel_level" not in after_offline
    await session.async_close()


@pytest.mark.parametrize("nested_tag", [None, 4, 5, 6, 7])
async def test_incomplete_cook_status_cannot_replace_live_snapshot(nested_tag):
    broken = tlv(1, b"\x00") + bytes((10, 2, 1))
    payload = broken if nested_tag is None else tlv(nested_tag, broken)
    connection = FakeConnection([routed(0x80, payload), routed(0x80, tlv(3, b"\x01"))])
    session = socket.WeberCloudSession(
        FakeHass(), FakeCloudClient(), APPLIANCE_ID, subscribe_delay=0
    )
    with (
        patch.object(socket, "connect", AsyncMock(return_value=connection)) as connect,
        patch.object(session._probe_targets, "sync", return_value=[]) as sync,
    ):
        assert (await session.async_request_status())["cook_mode_value"] == 1
        sync.assert_called_once()
        connect.assert_awaited_once()
    assert session.malformed_cook_statuses == 1
    assert session.received_cook_statuses == 2


async def test_malformed_cook_reports_alone_do_not_refresh_or_confirm_the_version():
    connection = FakeConnection([routed(0x80, b"\xff"), routed(0x80, b"\xff")])
    session = socket.WeberCloudSession(
        FakeHass(),
        FakeCloudClient(),
        APPLIANCE_ID,
        message_version=11,
        subscribe_delay=0,
        timeout=0.02,
    )
    with (
        patch.object(socket, "connect", AsyncMock(return_value=connection)),
        patch.object(session._probe_targets, "sync") as sync,
    ):
        with pytest.raises(TimeoutError):
            await session.async_request_status()
        sync.assert_not_called()
    assert session._last_cook_status_at is None
    assert session.message_version == 10
    assert session.receive_timeouts[0]["cook_statuses_before_timeout"] == 2
    assert session.receive_timeouts[0]["malformed_cook_statuses"] == 2


async def test_repeated_clocked_cook_report_cannot_restore_freshness_after_reconnect():
    def report(boot: int, uptime: int, mode: int = 1) -> bytes:
        return routed(
            0x80,
            tlv(9, boot.to_bytes(4, "little"))
            + tlv(10, uptime.to_bytes(8, "little"))
            + tlv(3, bytes([mode])),
        )

    original = report(1, 120)
    first = FakeConnection([original])
    replacement = FakeConnection([original])
    session = socket.WeberCloudSession(
        FakeHass(), FakeCloudClient(), APPLIANCE_ID, timeout=0.02, subscribe_delay=0
    )
    with patch.object(socket, "connect", AsyncMock(side_effect=[first, replacement])):
        await session.async_request_status()
        await session._async_close_connection()
        with pytest.raises(TimeoutError):
            await session.async_request_status()
        assert session._last_cook_status_at is None
        assert session.receive_timeouts[-1]["duplicate_cook_statuses"] == 1
        # Same temperature with a new clock, different data on the same
        # tick, a device reboot, and unclocked legacy frames each remain usable.
        for frame in (report(1, 121), report(1, 121, 2), report(2, 1), routed(0x80), routed(0x80)):
            replacement.responses.append(frame)
            assert (await session._async_receive_status())["kind"] == "cook_session_status"
    assert session.duplicate_cook_statuses == 1


@pytest.mark.asyncio
async def test_malformed_appliance_tlv_container_is_dropped_before_cache_mutation() -> None:
    valid_frame = tlv(1, b"\x40") + tlv(20, b"\x05")
    malformed_frame = tlv(1, b"\x50") + tlv(20, b"\x01") + bytes((10, 3, 0xAA))
    connection = FakeConnection(
        [routed(0x83, valid_frame), routed(0x80), routed(0x83, malformed_frame), routed(0x80)]
    )
    session = socket.WeberCloudSession(
        FakeHass(),  # type: ignore[arg-type]
        FakeCloudClient(),
        APPLIANCE_ID,
        timeout=0.1,
        subscribe_delay=0,
    )
    with patch.object(socket, "connect", AsyncMock(return_value=connection)):
        valid = await session.async_request_status()
        await session.async_request_status()

    assert session.ignored_messages == 1
    assert valid["battery_level"] == 64
    assert valid["fuel_level"] == "low"
    assert session._appliance_status["battery_level"] == 64
    assert session._appliance_status["fuel_level"] == "low"
    assert session.fuel_level_reports == 1
    assert session.fuel_level_code_counts["5"] == 1
    assert session.fuel_level_invalid_field_count == 0


@pytest.mark.asyncio
async def test_established_poll_accepts_late_status_on_the_same_socket() -> None:
    first = FakeConnection([routed(0x80)])
    session = socket.WeberCloudSession(
        FakeHass(),  # type: ignore[arg-type]
        FakeCloudClient(),
        APPLIANCE_ID,
        timeout=0.01,
        request_timeout=0.5,
        subscribe_delay=0,
    )

    async def delayed_status() -> bytes:
        await asyncio.sleep(0.15)
        return routed(0x80)

    with (
        patch.object(socket, "ESTABLISHED_POLL_TIMEOUT", 0.3),
        patch.object(socket, "connect", AsyncMock(return_value=first)) as connect,
    ):
        await session.async_request_status()
        assert session.receive_timeouts == []
        first.recv = AsyncMock(side_effect=delayed_status)  # type: ignore[method-assign]
        status = await session.async_request_status()

    assert status["kind"] == "cook_session_status"
    assert not first.closed
    assert_telemetry_requests(first)
    assert connect.await_count == 1
    assert session.fast_recoveries == 0
    assert session.subscription_renewals == 0
    assert session.received_cook_statuses == 2
    assert session.sent_requests == len(first.sent)
    assert session.receive_timeouts == []


@pytest.mark.asyncio
async def test_poll_just_after_a_cook_report_waits_for_the_next_regular_report() -> None:
    connection = FakeConnection([routed(0x80)])
    session = socket.WeberCloudSession(
        FakeHass(), FakeCloudClient(), APPLIANCE_ID, subscribe_delay=0
    )

    async def next_report() -> bytes:
        await asyncio.sleep(0.05)
        return routed(0x80)

    with (
        patch.object(socket, "STATUS_INTERVAL", 0.1),
        patch.object(socket, "ESTABLISHED_POLL_TIMEOUT", 0.01),
        patch.object(socket, "connect", AsyncMock(return_value=connection)) as connect,
    ):
        await session.async_request_status()
        connection.recv = AsyncMock(side_effect=next_report)  # type: ignore[method-assign]
        await session.async_request_status()

    connect.assert_awaited_once()
    assert session.received_cook_statuses == 2
    assert session.subscription_renewals == 0
    assert session.receive_timeouts == []
    assert assert_telemetry_requests(connection)[6:] == [0x07, 0x05]
    await session.async_close()


@pytest.mark.asyncio
async def test_established_poll_renews_read_only_subscription_once_on_same_socket() -> None:
    first = FakeConnection([routed(0x80), None, routed(0x80)])
    session = socket.WeberCloudSession(
        FakeHass(),
        FakeCloudClient(),
        APPLIANCE_ID,
        timeout=0.01,
        request_timeout=0.2,
        subscribe_delay=0,
    )
    with (
        patch.object(socket, "STATUS_INTERVAL", 0.01),
        patch.object(socket, "ESTABLISHED_POLL_TIMEOUT", 0.01),
        patch.object(socket, "POST_RENEWAL_POLL_TIMEOUT", 0.01),
        patch.object(socket, "connect", AsyncMock(return_value=first)) as connect,
    ):
        await session.async_request_status()
        status = await session.async_request_status()

    assert status["kind"] == "cook_session_status"
    assert not first.closed
    assert connect.await_count == 1
    assert session.socket_connections == 1
    assert session.fast_recoveries == 0
    assert session.subscription_renewals == 1
    assert session.received_cook_statuses == 2
    assert len(session.receive_timeouts) == 1
    assert all(row["cook_statuses_before_timeout"] == 0 for row in session.receive_timeouts)
    requests = assert_telemetry_requests(first)
    # The bootstrap, one poll, then a renewal without the capability reads.
    assert requests == [0x0E, 0x05, 0x07] * 2 + [0x07, 0x05] + [0x05, 0x07]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [socket.ConnectionClosed(None, None), OSError("socket lost")])
async def test_socket_lost_while_renewing_gets_one_replacement(failure: Exception) -> None:
    first = FakeConnection([routed(0x80), None])
    second = FakeConnection([routed(0x80)])
    session = socket.WeberCloudSession(
        FakeHass(), FakeCloudClient(), APPLIANCE_ID, subscribe_delay=0
    )
    with (
        patch.object(socket, "STATUS_INTERVAL", 0.01),
        patch.object(socket, "ESTABLISHED_POLL_TIMEOUT", 0.01),
        patch.object(socket, "connect", AsyncMock(side_effect=[first, second])) as connect,
    ):
        await session.async_request_status()
        # The two established poll reads succeed. The first renewal read fails.
        with patch.object(first, "send", AsyncMock(side_effect=[None, None, failure])):
            status = await session.async_request_status()

    assert status["kind"] == "cook_session_status"
    assert first.closed and not second.closed
    assert connect.await_count == 2
    assert session.fast_recoveries == 1
    assert session.subscription_renewals == 0
    assert_telemetry_requests(second)


def test_quiet_poll_leaves_room_for_replacement_before_network_setup() -> None:
    # A Hub has taken 10.65 seconds to deliver the replacement's first status.
    # Include the normal poll interval and pacing for both six-read subscriptions.
    session = socket.WeberCloudSession(FakeHass(), FakeCloudClient(), APPLIANCE_ID)
    seconds_before_replacement_read = (
        socket.STATUS_INTERVAL
        + socket.ESTABLISHED_POLL_TIMEOUT
        + socket.POST_RENEWAL_POLL_TIMEOUT
        + 2 * 6 * session.subscribe_delay
    )
    assert seconds_before_replacement_read + session.timeout < socket.CLOUD_READING_MAX_AGE


@pytest.mark.asyncio
@pytest.mark.parametrize("wifi,expected_retries", [(2, 1), (1, 0)])
async def test_cook_only_retry_requires_a_current_confirmed_connection(wifi, expected_retries):
    appliance = routed(0x83, tlv(4, b"\x03") + tlv(15, bytes([wifi])))
    connection = FakeConnection([routed(0x80), appliance, None, routed(0x80)])
    session = socket.WeberCloudSession(
        FakeHass(), FakeCloudClient(), APPLIANCE_ID, subscribe_delay=0
    )
    with (
        patch.object(socket, "STATUS_INTERVAL", 0.01),
        patch.object(socket, "ESTABLISHED_POLL_TIMEOUT", 0.01),
        patch.object(socket, "connect", AsyncMock(return_value=connection)) as connect,
    ):
        await session.async_request_status()
        assert (await session.async_request_status())["kind"] == "cook_session_status"
    connect.assert_awaited_once()
    assert session.cook_only_retries == expected_retries
    assert session.subscription_renewals == 1 - expected_retries
    if expected_retries:
        assert assert_telemetry_requests(connection)[8:] == [0x05]


@pytest.mark.asyncio
async def test_silent_cook_only_retry_reconnects_before_freshness_deadline() -> None:
    connected = routed(0x83, tlv(4, b"\x03") + tlv(15, b"\x02"))
    partial = routed(0x83, tlv(1, b"\x40"))
    first = FakeConnection([routed(0x80), connected, None, partial, None])
    second = FakeConnection([routed(0x80)])
    session = socket.WeberCloudSession(
        FakeHass(),
        FakeCloudClient(),
        APPLIANCE_ID,
        timeout=0.01,
        request_timeout=0.5,
        subscribe_delay=0,
    )
    with (
        patch.object(socket, "STATUS_INTERVAL", 0.1),
        patch.object(socket, "ESTABLISHED_POLL_TIMEOUT", 0.1),
        patch.object(socket, "POST_RENEWAL_POLL_TIMEOUT", 0.01),
        patch.object(socket, "connect", AsyncMock(side_effect=[first, second])) as connect,
    ):
        await session.async_request_status()
        last_status_at = session._last_cook_status_at
        status = await session.async_request_status()

    assert status["kind"] == "cook_session_status"
    assert first.closed
    assert not second.closed
    assert connect.await_count == 2
    assert session.socket_connections == 2
    assert session.fast_recoveries == 1
    assert session.subscription_renewals == 0
    assert session.cook_only_retries == 1
    assert len(session.receive_timeouts) == 2
    assert all(row["cook_statuses_before_timeout"] == 0 for row in session.receive_timeouts)
    assert all(row["message_types"] == [0x83] for row in session.receive_timeouts)
    assert [row["appliance_connections"] for row in session.receive_timeouts] == [
        [{"cloud": "connected", "wifi": "connected"}],
        [{"cloud": None, "wifi": None}],
    ]
    assert last_status_at is not None
    assert session._last_cook_status_at is not None
    assert session._last_cook_status_at > last_status_at
    assert assert_telemetry_requests(first) == [0x0E, 0x05, 0x07] * 2 + [0x07, 0x05, 0x05]
    assert_telemetry_requests(second)


@pytest.mark.asyncio
async def test_initial_timeout_records_non_cook_frames_and_allows_a_new_session() -> None:
    incomplete = routed(0x83, tlv(4, b"\x03") * 2 + tlv(15, b""))
    disconnected = routed(0x83, tlv(4, b"\x01"))
    first = FakeConnection([incomplete, disconnected, None])
    second = FakeConnection([routed(0x80)])
    session = socket.WeberCloudSession(
        FakeHass(),  # type: ignore[arg-type]
        FakeCloudClient(),
        APPLIANCE_ID,
        timeout=0.005,
        request_timeout=1.0,
        subscribe_delay=0,
    )
    with (
        patch.object(socket.ssl, "create_default_context", return_value=object()),
        patch.object(socket, "connect", AsyncMock(side_effect=[first, second])),
        patch.object(session.cloud_client, "wake_messaging", side_effect=["online", None]),
    ):
        with pytest.raises(TimeoutError):
            await session.async_request_status()
        observation = session.relay_at_connect
        assert observation is not None and observation["state"] == "online"
        assert observation["checked_at"] <= session.receive_timeouts[0]["occurred_at"]
        assert session.receive_timeouts[0]["relay_at_connect"] == observation
        await session._async_close_connection()
        result = await session.async_request_status()
        assert session.relay_at_connect is None

    assert result["kind"] == "cook_session_status"
    assert session.fast_recoveries == 0
    assert session.received_messages == 3
    assert session.received_cook_statuses == 1
    assert session.receive_timeouts[0]["messages_before_timeout"] == 2
    assert session.receive_timeouts[0]["cook_statuses_before_timeout"] == 0
    assert session.receive_timeouts[0]["message_types"] == [0x83, 0x83]
    assert session.receive_timeouts[0]["appliance_connections"] == [
        {"cloud": "invalid", "wifi": "invalid"},
        {"cloud": "disconnected", "wifi": None},
    ]
    assert session.receive_timeouts[0]["socket_connections"] == 1
    assert session.last_failure_phase == "status_window_timeout"


@pytest.mark.asyncio
async def test_request_budget_bounds_a_stalled_connect() -> None:
    gate = asyncio.Event()

    async def stalled_connect(*_args: object, **_kwargs: object) -> FakeConnection:
        await gate.wait()
        return FakeConnection([routed(0x80)])

    session = socket.WeberCloudSession(
        FakeHass(),
        FakeCloudClient(),
        APPLIANCE_ID,
        timeout=1.0,
        request_timeout=0.02,
        subscribe_delay=0,
    )
    with (
        patch.object(socket.ssl, "create_default_context", return_value=object()),
        patch.object(socket, "connect", AsyncMock(side_effect=stalled_connect)) as connect,
    ):
        with pytest.raises(TimeoutError):
            await session.async_request_status()
    assert session.last_failure_phase == "request_window_timeout"
    connect.assert_awaited_once()
    assert session._connection is None


@pytest.mark.asyncio
async def test_expired_request_window_does_not_retry_a_timeout() -> None:
    class ExpiredWindow:
        async def __aenter__(self) -> ExpiredWindow:
            return self

        async def __aexit__(self, *_args: object) -> bool:
            return False

        def expired(self) -> bool:
            return True

    session = socket.WeberCloudSession(FakeHass(), FakeCloudClient(), APPLIANCE_ID)
    with (
        patch.object(socket.asyncio, "timeout_at", return_value=ExpiredWindow()),
        patch.object(
            session,
            "_async_request_status_once",
            AsyncMock(side_effect=TimeoutError),
        ) as request,
    ):
        with pytest.raises(TimeoutError):
            await session.async_request_status()

    request.assert_awaited_once()
    assert session.last_failure_phase == "request_window_timeout"


@pytest.mark.asyncio
async def test_request_budget_bounds_stalled_send_and_receive() -> None:
    gate = asyncio.Event()
    connection = FakeConnection()

    async def stalled_io(*_args: object, **_kwargs: object) -> object:
        await gate.wait()
        return None

    connection.send = AsyncMock(side_effect=stalled_io)  # type: ignore[method-assign]
    session = socket.WeberCloudSession(
        FakeHass(),
        FakeCloudClient(),
        APPLIANCE_ID,
        message_version=11,
        timeout=1.0,
        request_timeout=0.02,
        subscribe_delay=0,
    )
    with (
        patch.object(socket.ssl, "create_default_context", return_value=MagicMock()),
        patch.object(socket, "connect", AsyncMock(return_value=connection)) as connect,
    ):
        with pytest.raises(TimeoutError):
            await session.async_request_status()
    assert session.last_failure_phase == "request_window_timeout"
    assert session.message_version == 11
    connect.assert_awaited_once()
    await session.async_close()
    assert connection.closed

    connection = FakeConnection()
    connection.recv = AsyncMock(side_effect=stalled_io)  # type: ignore[method-assign]
    session = socket.WeberCloudSession(
        FakeHass(),
        FakeCloudClient(),
        APPLIANCE_ID,
        message_version=11,
        timeout=1.0,
        request_timeout=0.02,
        subscribe_delay=0,
    )
    with (
        patch.object(socket.ssl, "create_default_context", return_value=MagicMock()),
        patch.object(socket, "connect", AsyncMock(return_value=connection)) as connect,
    ):
        with pytest.raises(TimeoutError):
            await session.async_request_status()
    assert session.last_failure_phase == "request_window_timeout"
    assert session.message_version == 10
    connect.assert_awaited_once()
    await session.async_close()
    assert connection.closed


@pytest.mark.asyncio
async def test_cancelled_status_run_closes_stalled_socket() -> None:
    started = asyncio.Event()
    gate = asyncio.Event()
    connection = FakeConnection()

    async def stalled_recv() -> object:
        started.set()
        await gate.wait()
        return None

    connection.recv = stalled_recv  # type: ignore[method-assign]
    session = socket.WeberCloudSession(
        FakeHass(),
        FakeCloudClient(),
        APPLIANCE_ID,
        timeout=1.0,
        request_timeout=1.0,
        subscribe_delay=0,
    )
    with patch.object(socket, "connect", AsyncMock(return_value=connection)):
        task = asyncio.create_task(session.async_run(MagicMock(), MagicMock()))
        await asyncio.wait_for(started.wait(), timeout=0.1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert connection.closed
    assert session._connection is None


@pytest.mark.asyncio
async def test_timed_out_wake_job_is_shared_instead_of_duplicated() -> None:
    class BlockingWakeHass(FakeHass):
        def __init__(self) -> None:
            self.wake_started = asyncio.Event()
            self.release_wake = asyncio.Event()
            self.wake_job_count = 0

        async def async_add_executor_job(self, target: object, *args: object) -> object:
            if getattr(target, "__name__", "") == "wake_messaging":
                self.wake_job_count += 1
                self.wake_started.set()
                await self.release_wake.wait()
            return target(*args)  # type: ignore[operator]

    hass = BlockingWakeHass()
    session = socket.WeberCloudSession(
        hass,  # type: ignore[arg-type]
        FakeCloudClient(),
        APPLIANCE_ID,
        request_timeout=0.02,
        subscribe_delay=0,
    )
    with pytest.raises(TimeoutError):
        await session.async_request_status()
    await asyncio.wait_for(hass.wake_started.wait(), timeout=0.1)

    with pytest.raises(TimeoutError):
        await session.async_request_status()
    assert hass.wake_job_count == 1

    pending_wake = session._wake_future
    assert pending_wake is not None
    hass.release_wake.set()
    await pending_wake
    await asyncio.sleep(0)
    assert hass.wake_job_count == 1
    assert session.cloud_client.wake_calls == [APPLIANCE_ID]
    assert session._wake_future is None


@pytest.mark.asyncio
async def test_completed_old_wake_does_not_clear_replacement_future() -> None:
    class DeferredHass(FakeHass):
        def __init__(self) -> None:
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        async def async_add_executor_job(self, target: object, *args: object) -> object:
            self.started.set()
            await self.release.wait()
            return target(*args)  # type: ignore[operator]

    hass = DeferredHass()
    session = socket.WeberCloudSession(hass, FakeCloudClient(), APPLIANCE_ID)  # type: ignore[arg-type]
    caller = asyncio.create_task(session._async_wake_messaging())
    await asyncio.wait_for(hass.started.wait(), timeout=0.1)
    old_future = session._wake_future
    assert old_future is not None
    replacement = asyncio.get_running_loop().create_future()
    session._wake_future = replacement

    hass.release.set()
    await caller
    await asyncio.sleep(0)

    assert old_future.done()
    assert old_future.exception() is None
    assert session._wake_future is replacement
    replacement.cancel()


@pytest.mark.asyncio
async def test_cancelled_wake_future_is_cleared_without_reading_exception() -> None:
    class DeferredHass(FakeHass):
        def __init__(self) -> None:
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        async def async_add_executor_job(self, target: object, *args: object) -> object:
            self.started.set()
            await self.release.wait()
            return target(*args)  # type: ignore[operator]

    hass = DeferredHass()
    session = socket.WeberCloudSession(hass, FakeCloudClient(), APPLIANCE_ID)  # type: ignore[arg-type]
    caller = asyncio.create_task(session._async_wake_messaging())
    await asyncio.wait_for(hass.started.wait(), timeout=0.1)
    wake_future = session._wake_future
    assert wake_future is not None
    wake_future.cancel()

    with pytest.raises(asyncio.CancelledError):
        await caller
    await asyncio.sleep(0)

    assert session._wake_future is None


@pytest.mark.asyncio
async def test_expiring_token_rotates_socket_before_next_request() -> None:
    first = FakeConnection([routed(0x80)])
    second = FakeConnection([routed(0x80)])
    cloud = FakeCloudClient()
    session = socket.WeberCloudSession(
        FakeHass(),  # type: ignore[arg-type]
        cloud,
        APPLIANCE_ID,
        timeout=0.1,
        subscribe_delay=0,
    )
    with patch.object(socket, "connect", AsyncMock(side_effect=[first, second])) as connect:
        await session.async_request_status()
        cloud.refresh_required = True
        await session.async_request_status()

    assert first.closed is True
    assert_telemetry_requests(first)
    assert {0x05, 0x07, 0x0E} <= set(assert_telemetry_requests(second))
    assert cloud.token_calls == 2
    assert connect.await_count == 2


@pytest.mark.asyncio
async def test_recovery_timer_waits_for_fresh_cook_status() -> None:
    connection = FakeConnection([routed(0x83, tlv(1, bytes([64]))), None])
    session = socket.WeberCloudSession(
        FakeHass(), FakeCloudClient(), APPLIANCE_ID, timeout=0.01, subscribe_delay=0
    )
    with patch.object(socket, "connect", AsyncMock(return_value=connection)):
        await session._async_connect()
        session._recovery_started_at = 10.0
        with pytest.raises(TimeoutError):
            await session._async_receive_status()
        assert session.last_recovery_seconds is None
        assert session.max_recovery_seconds is None

        connection.responses.append(routed(0x80))
        with patch.object(socket.time, "monotonic", return_value=25.0):
            status = await session._async_receive_status()

    assert status["kind"] == "cook_session_status"
    assert session.last_recovery_seconds == 15.0
    assert session.max_recovery_seconds == 15.0
    assert session._recovery_started_at is None


@pytest.mark.asyncio
async def test_reconnect_preserves_cached_appliance_status() -> None:
    first = FakeConnection(
        [
            routed(
                0x83,
                tlv(1, bytes([64]))
                + tlv(2, bytes([1]))
                + tlv(4, bytes([3]))
                + tlv(10, (-61).to_bytes(4, "little", signed=True))
                + tlv(14, b"rev-b")
                + tlv(15, bytes([2]))
                + tlv(17, bytes([1]))
                + tlv(19, b"2.0.3_7398")
                + tlv(20, bytes([5]))
                + tlv(27, bytes([18])),
            ),
            routed(0x80),
        ]
    )
    # A newly subscribed socket can deliver cook status before the first fresh
    # appliance-status frame. The previous complete snapshot must bridge that
    # reconnect instead of briefly publishing unknown hub-level telemetry.
    second = FakeConnection([routed(0x80)])
    cloud = FakeCloudClient()
    session = socket.WeberCloudSession(
        FakeHass(),  # type: ignore[arg-type]
        cloud,
        APPLIANCE_ID,
        timeout=0.1,
        subscribe_delay=0,
    )
    with patch.object(socket, "connect", AsyncMock(side_effect=[first, second])):
        before_reconnect = await session.async_request_status()
        cloud.refresh_required = True
        after_reconnect = await session.async_request_status()

    assert before_reconnect["battery_level"] == 64
    assert after_reconnect["battery_level"] == 64
    assert after_reconnect["is_charging"] is True
    assert after_reconnect["wifi_signal_strength"] == -61
    assert after_reconnect["wifi_connection_status"] == "connected"
    assert "cloud_connection_status" not in after_reconnect
    assert after_reconnect["device_state"] == "active"
    assert before_reconnect["fuel_level"] == "low"
    assert before_reconnect["fuel_percent"] == 18
    assert after_reconnect["fuel_level"] == "low"
    assert after_reconnect["fuel_percent"] == 18
    assert "software_version" not in after_reconnect
    assert "hardware_version" not in after_reconnect
    assert first.closed is True
    assert session.received_types == [0x83, 0x80, 0x80]


@pytest.mark.asyncio
async def test_text_frames_are_ignored_and_rejection_is_actionable() -> None:
    connection = FakeConnection(["text", routed(0x87)])
    session = socket.WeberCloudSession(
        FakeHass(),  # type: ignore[arg-type]
        FakeCloudClient(),
        APPLIANCE_ID,
        timeout=0.1,
        subscribe_delay=0,
    )
    with patch.object(socket, "connect", AsyncMock(return_value=connection)) as connect:
        with pytest.raises(socket.WeberCloudSocketError, match="rejected"):
            await session.async_request_status()
    connect.assert_awaited_once()


@pytest.mark.asyncio
async def test_unusable_messages_are_dropped_without_replacing_the_socket() -> None:
    wrong_source = socket.encode_routed_message("33" * 16, DEVICE_ID, 7, 0x80)
    wrong_target = socket.encode_routed_message(APPLIANCE_ID, "33" * 16, 7, 0x80)
    connection = FakeConnection([wrong_source, wrong_target, b"short", routed(0x80)])
    session = socket.WeberCloudSession(
        FakeHass(),  # type: ignore[arg-type]
        FakeCloudClient(),
        APPLIANCE_ID,
        timeout=0.1,
        subscribe_delay=0,
    )
    with patch.object(socket, "connect", AsyncMock(return_value=connection)) as connect:
        assert (await session.async_request_status())["kind"] == "cook_session_status"
    connect.assert_awaited_once()
    assert not connection.closed
    assert session.ignored_messages == 3
    assert session.received_cook_statuses == 1


@pytest.mark.asyncio
async def test_rejected_companion_token_is_classified_for_repair() -> None:
    cloud = FakeCloudClient()
    cloud.token = MagicMock(side_effect=WeberCloudAuthError("HTTP 403"))  # type: ignore[method-assign]
    session = socket.WeberCloudSession(
        FakeHass(),  # type: ignore[arg-type]
        cloud,
        APPLIANCE_ID,
        timeout=0.1,
        subscribe_delay=0,
    )

    with patch.object(socket, "connect", AsyncMock()) as connect:
        with pytest.raises(socket.WeberCloudCredentialError, match="rejected"):
            await session.async_request_status()
    connect.assert_not_awaited()


@pytest.mark.asyncio
async def test_rejected_wake_or_websocket_upgrade_is_classified() -> None:
    cloud = FakeCloudClient()
    cloud.wake_messaging = MagicMock(  # type: ignore[method-assign]
        side_effect=WeberCloudAuthError("HTTP 403")
    )
    session = socket.WeberCloudSession(
        FakeHass(),  # type: ignore[arg-type]
        cloud,
        APPLIANCE_ID,
        timeout=0.1,
        subscribe_delay=0,
    )
    with patch.object(socket, "connect", AsyncMock()) as connect:
        with pytest.raises(socket.WeberCloudCredentialError, match="rejected"):
            await session.async_request_status()
    connect.assert_not_awaited()

    cloud = FakeCloudClient()
    session = socket.WeberCloudSession(
        FakeHass(),  # type: ignore[arg-type]
        cloud,
        APPLIANCE_ID,
        timeout=0.1,
        subscribe_delay=0,
    )
    forbidden_upgrade = socket.InvalidStatus(SimpleNamespace(status_code=403))
    with patch.object(socket, "connect", AsyncMock(side_effect=forbidden_upgrade)) as connect:
        with pytest.raises(socket.WeberCloudCredentialError, match="rejected"):
            await session.async_request_status()
    connect.assert_awaited_once()


@pytest.mark.asyncio
async def test_revoked_bearer_token_is_replaced_once_before_reporting_rejection() -> None:
    def session_for(cloud: FakeCloudClient) -> socket.WeberCloudSession:
        return socket.WeberCloudSession(
            FakeHass(), cloud, APPLIANCE_ID, timeout=0.1, subscribe_delay=0
        )

    unauthorized = socket.InvalidStatus(SimpleNamespace(status_code=401))
    cloud = FakeCloudClient()
    connection = FakeConnection([routed(0x80)])
    with patch.object(
        socket, "connect", AsyncMock(side_effect=[unauthorized, connection])
    ) as connect:
        await session_for(cloud).async_request_status()
    assert [args.kwargs["additional_headers"] for args in connect.await_args_list] == [
        {"Authorization": "Bearer token"},
        {"Authorization": "Bearer fresh-token"},
    ]

    unavailable = socket.InvalidStatus(SimpleNamespace(status_code=503))
    for second, expected in (
        (unauthorized, socket.WeberCloudCredentialError),
        (unavailable, socket.InvalidStatus),
    ):
        with patch.object(
            socket, "connect", AsyncMock(side_effect=[unauthorized, second])
        ) as connect:
            with pytest.raises(expected):
                await session_for(FakeCloudClient()).async_request_status()
        assert connect.await_count == 2

    cloud = FakeCloudClient()
    cloud.authenticate = MagicMock(side_effect=WeberCloudAuthError("HTTP 403"))
    with patch.object(socket, "connect", AsyncMock(side_effect=unauthorized)) as connect:
        with pytest.raises(socket.WeberCloudCredentialError, match="rejected"):
            await session_for(cloud).async_request_status()
    connect.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("second", ["accepted", "wake refused", "socket refused"])
async def test_token_refused_by_the_relay_check_is_replaced_once(second: str) -> None:
    cloud = FakeCloudClient()
    cloud.authenticate = MagicMock(return_value="fresh-token")
    refused = WeberCloudTokenError("Weber cloud returned HTTP 401")
    cloud.wake_messaging = MagicMock(
        side_effect=[refused, refused if second == "wake refused" else "online"]
    )
    session = socket.WeberCloudSession(
        FakeHass(), cloud, APPLIANCE_ID, timeout=0.1, subscribe_delay=0
    )
    unauthorized = socket.InvalidStatus(SimpleNamespace(status_code=401))
    upgrade = unauthorized if second == "socket refused" else FakeConnection([routed(0x80)])
    with patch.object(socket, "connect", AsyncMock(side_effect=[upgrade])) as connect:
        if second == "accepted":
            await session.async_request_status()
        else:
            with pytest.raises(socket.WeberCloudCredentialError, match="rejected"):
                await session.async_request_status()
    cloud.authenticate.assert_called_once_with()
    headers = [args.kwargs["additional_headers"] for args in connect.await_args_list]
    assert headers == (
        [] if second == "wake refused" else [{"Authorization": "Bearer fresh-token"}]
    )


@pytest.mark.asyncio
async def test_run_publishes_status_and_cancellation_closes_socket() -> None:
    connection = FakeConnection([routed(0x80)])
    session = socket.WeberCloudSession(
        FakeHass(),  # type: ignore[arg-type]
        FakeCloudClient(),
        APPLIANCE_ID,
        timeout=0.1,
        subscribe_delay=0,
    )
    statuses: list[dict[str, object]] = []
    errors: list[str] = []
    with patch.object(socket, "connect", AsyncMock(return_value=connection)):
        task = asyncio.create_task(session.async_run(statuses.append, errors.append))
        for _ in range(20):
            if statuses:
                break
            await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert statuses[0]["kind"] == "cook_session_status"
    assert errors == []
    assert connection.closed is True


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_phase", ["connect", "send", "receive"])
async def test_run_recovers_from_startup_failure_with_only_telemetry_reads(
    failure_phase: str,
) -> None:
    first = FakeConnection([OSError("offline")])
    second = FakeConnection([routed(0x83, tlv(1, b"\x40")), routed(0x80)])
    session = socket.WeberCloudSession(
        FakeHass(), FakeCloudClient(), APPLIANCE_ID, timeout=0.1, subscribe_delay=0
    )
    statuses: list[dict[str, object]] = []
    errors: list[str] = []

    async def fail_during_bootstrap(data: bytes) -> None:
        first.sent.append(data)
        if len(first.sent) == 2:
            raise OSError("offline")

    if failure_phase == "send":
        first.send = fail_during_bootstrap

    def publish_status(status: dict[str, object]) -> None:
        statuses.append(status)
        session._closed = True
        session.async_wake()

    def publish_error(error: str) -> None:
        errors.append(error)
        session.async_wake()

    initial = OSError("offline") if failure_phase == "connect" else first
    with patch.object(socket, "connect", AsyncMock(side_effect=[initial, second])) as connect:
        await asyncio.wait_for(session.async_run(publish_status, publish_error), timeout=1)

    assert len(errors) == 1
    assert "offline" in errors[0]
    assert len(statuses) == 1
    assert statuses[0]["battery_level"] == 64
    assert connect.await_count == 2
    if failure_phase != "connect":
        assert first.closed
        assert_telemetry_requests(first)
    assert {0x05, 0x07, 0x0E} <= set(assert_telemetry_requests(second))
    assert second.closed


@pytest.mark.asyncio
async def test_run_normalizes_connection_error_and_reconnects() -> None:
    connection = FakeConnection()
    session = socket.WeberCloudSession(
        FakeHass(),  # type: ignore[arg-type]
        FakeCloudClient(),
        APPLIANCE_ID,
        timeout=0.01,
        subscribe_delay=0,
    )
    errors: list[str] = []
    connect = AsyncMock(side_effect=[OSError("offline"), connection])
    with patch.object(socket, "connect", connect):
        task = asyncio.create_task(session.async_run(MagicMock(), errors.append))
        for _ in range(20):
            if errors:
                break
            await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert "offline" in errors[0]
    assert session._connection is None


@pytest.mark.asyncio
async def test_recovery_duration_uses_first_of_repeated_failures() -> None:
    session = socket.WeberCloudSession(FakeHass(), FakeCloudClient(), APPLIANCE_ID)
    statuses: list[dict[str, object]] = []
    errors: list[str] = []
    attempts = 0

    async def request_status() -> dict[str, object]:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise OSError(f"offline {attempts}")
        session._connection = FakeConnection([routed(0x80)])  # type: ignore[assignment]
        return await session._async_receive_status()

    def publish_status(status: dict[str, object]) -> None:
        statuses.append(status)
        session._closed = True
        session.async_wake()

    def publish_error(message: str) -> None:
        errors.append(message)
        session.async_wake()

    monotonic = MagicMock(side_effect=[380.0, 389.0])
    with (
        patch.object(session, "async_request_status", AsyncMock(side_effect=request_status)),
        patch.object(socket, "time", SimpleNamespace(monotonic=monotonic)),
    ):
        task = asyncio.create_task(session.async_run(publish_status, publish_error))
        for _ in range(100):
            if statuses:
                break
            await asyncio.sleep(0)
        if not statuses:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            pytest.fail("recovery did not reach a fresh cook status")
        await task

    assert attempts == 3
    assert len(errors) == 2
    assert statuses[0]["kind"] == "cook_session_status"
    assert session.last_recovery_seconds == 9.0
    assert session.max_recovery_seconds == 9.0
    assert monotonic.call_count == 2


@pytest.mark.asyncio
async def test_close_is_idempotent_and_wake_interrupts_delay() -> None:
    connection = FakeConnection()
    session = socket.WeberCloudSession(
        FakeHass(),  # type: ignore[arg-type]
        FakeCloudClient(),
        APPLIANCE_ID,
    )
    session._connection = connection  # type: ignore[assignment]
    session.async_wake()
    assert session._wake.is_set()
    await session.async_close()
    await session.async_close()
    assert connection.closed is True


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [ConnectionResetError(), socket.ConnectionClosed(None, None)])
async def test_established_socket_recovers_once_without_failure_state(failure: Exception) -> None:
    first = FakeConnection([routed(0x80), failure])
    second = FakeConnection([routed(0x80)])
    session = socket.WeberCloudSession(
        FakeHass(), FakeCloudClient(), APPLIANCE_ID, timeout=0.01, subscribe_delay=0
    )
    with patch.object(socket, "connect", AsyncMock(side_effect=[first, second])) as connect:
        await session.async_request_status()
        status = await session.async_request_status()
    assert status["kind"] == "cook_session_status"
    assert first.closed
    assert session.fast_recoveries == 1
    assert session.socket_connections == 2
    assert connect.await_count == 2
    assert_telemetry_requests(first)
    assert {0x05, 0x07, 0x0E} <= set(assert_telemetry_requests(second))


@pytest.mark.asyncio
async def test_fast_reconnect_failure_is_bounded_and_propagates() -> None:
    first = FakeConnection([routed(0x80), ConnectionResetError()])
    second = FakeConnection([ConnectionResetError("still disconnected")])
    session = socket.WeberCloudSession(
        FakeHass(), FakeCloudClient(), APPLIANCE_ID, timeout=0.01, subscribe_delay=0
    )
    with patch.object(socket, "connect", AsyncMock(side_effect=[first, second])) as connect:
        await session.async_request_status()
        with pytest.raises(ConnectionResetError, match="still disconnected"):
            await session.async_request_status()
    assert session.fast_recoveries == 0
    assert connect.await_count == 2
    assert_telemetry_requests(first)
    assert_telemetry_requests(second)


@pytest.mark.asyncio
async def test_established_status_timeout_reaches_freshness_limit_without_reconnect() -> None:
    first = FakeConnection([routed(0x80), None])
    session = socket.WeberCloudSession(
        FakeHass(),
        FakeCloudClient(),
        APPLIANCE_ID,
        timeout=0.5,
        request_timeout=1.0,
        subscribe_delay=0,
    )
    with (
        patch.object(socket, "CLOUD_READING_MAX_AGE", 0.05),
        patch.object(socket, "ESTABLISHED_POLL_TIMEOUT", 0.5),
        patch.object(socket, "connect", AsyncMock(return_value=first)) as connect,
    ):
        await session.async_request_status()
        session._last_cook_status_at = asyncio.get_running_loop().time() - 0.04
        with pytest.raises(TimeoutError):
            await session.async_request_status()

    assert not first.closed
    assert connect.await_count == 1
    assert session.socket_connections == 1
    assert session.fast_recoveries == 0
    assert session.subscription_renewals == 0
    assert session.last_failure_phase == "request_window_timeout"
    assert_telemetry_requests(first)


@pytest.mark.asyncio
async def test_silent_replacement_cannot_restart_the_freshness_clock() -> None:
    first = FakeConnection([routed(0x80), None])
    session = socket.WeberCloudSession(
        FakeHass(),
        FakeCloudClient(),
        APPLIANCE_ID,
        timeout=0.5,
        request_timeout=1.0,
        subscribe_delay=0,
    )
    with (
        patch.object(socket, "CLOUD_READING_MAX_AGE", 0.2),
        patch.object(socket, "ESTABLISHED_POLL_TIMEOUT", 0.5),
        patch.object(socket, "connect", AsyncMock(return_value=first)) as connect,
    ):
        await session.async_request_status()
        last_status_at = asyncio.get_running_loop().time() - 0.1
        session._last_cook_status_at = last_status_at
        with pytest.raises(TimeoutError):
            await session.async_request_status()

    assert connect.await_count == 1
    assert session.last_failure_phase == "request_window_timeout"
    assert session.fast_recoveries == 0
    assert session._last_cook_status_at == last_status_at
    await session.async_close()


@pytest.mark.asyncio
@pytest.mark.parametrize("rejoins", [False, True], ids=["silent", "cloud-rejoin"])
async def test_replacement_recovers_once_within_original_freshness_deadline(rejoins: bool) -> None:
    original = FakeConnection([routed(0x80), None, None])
    reports = (
        [routed(0x83, tlv(4, bytes([state])) + tlv(15, b"\x02")) for state in (2, 3)]
        if rejoins
        else []
    )
    replacement = FakeConnection([*reports, None])
    recovered = FakeConnection([routed(0x80)])
    session = socket.WeberCloudSession(
        FakeHass(),
        FakeCloudClient(),
        APPLIANCE_ID,
        request_timeout=30,
        subscribe_delay=0,
    )
    last_update = asyncio.get_running_loop().time() - 6.4

    with (
        patch.object(
            socket,
            "connect",
            AsyncMock(
                side_effect=[
                    original,
                    replacement,
                    recovered,
                ]
            ),
        ) as connect,
        patch.object(socket, "RECONNECT_DELAYS", (1.0,)),
    ):
        await session.async_request_status()
        session.receive_timeouts = [{"messages_before_timeout": 99} for _ in range(5)]
        session._last_cook_status_at = last_update
        status = await session.async_request_status()

    elapsed_since_last_update = asyncio.get_running_loop().time() - last_update
    assert status["kind"] == "cook_session_status"
    assert 26.0 <= elapsed_since_last_update < 30.0
    assert connect.await_count == 3
    assert session.fast_recoveries == 1
    assert [row["messages_before_timeout"] for row in session.receive_timeouts] == [
        99,
        99,
        0,
        0,
        len(reports),
    ]
    assert replacement.closed
    await session.async_close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reports",
    [
        [routed(0x88)],
        [routed(0x83, tlv(4, b"\x03") + tlv(15, b"\x02"))],
        [routed(0x83, tlv(4, bytes([state])) + tlv(15, b"\x02")) for state in (3, 2)],
    ],
    ids=["capabilities-only", "steady-connected", "still-connecting"],
)
async def test_replacement_without_a_cloud_rejoin_does_not_retry(reports: list[bytes]) -> None:
    original = FakeConnection([routed(0x80), None, None])
    replacement = FakeConnection([*reports, None])
    session = socket.WeberCloudSession(
        FakeHass(),
        FakeCloudClient(),
        APPLIANCE_ID,
        timeout=0.02,
        request_timeout=1,
        subscribe_delay=0,
    )
    with (
        patch.object(socket, "STATUS_INTERVAL", 0.01),
        patch.object(socket, "ESTABLISHED_POLL_TIMEOUT", 0.01),
        patch.object(socket, "POST_RENEWAL_POLL_TIMEOUT", 0.01),
        patch.object(socket, "connect", AsyncMock(side_effect=[original, replacement])) as connect,
    ):
        await session.async_request_status()
        with pytest.raises(TimeoutError):
            await session.async_request_status()

    assert connect.await_count == 2
    assert session.receive_timeouts[-1]["messages_before_timeout"] == len(reports)
    assert session.fast_recoveries == 0
    await session.async_close()


@pytest.mark.asyncio
async def test_replacement_does_not_retry_without_backoff_and_read_budget() -> None:
    original = FakeConnection([routed(0x80), None, None])
    replacement = FakeConnection([None])
    session = socket.WeberCloudSession(
        FakeHass(),
        FakeCloudClient(),
        APPLIANCE_ID,
        timeout=0.03,
        request_timeout=1,
        subscribe_delay=0,
    )
    with (
        patch.object(socket, "CLOUD_READING_MAX_AGE", 0.075),
        patch.object(socket, "STATUS_INTERVAL", 0.01),
        patch.object(socket, "ESTABLISHED_POLL_TIMEOUT", 0.01),
        patch.object(socket, "POST_RENEWAL_POLL_TIMEOUT", 0.01),
        patch.object(socket, "RECONNECT_DELAYS", (0.01,)),
        patch.object(socket, "connect", AsyncMock(side_effect=[original, replacement])) as connect,
    ):
        await session.async_request_status()
        session._last_cook_status_at = asyncio.get_running_loop().time() - 0.02
        with pytest.raises(TimeoutError):
            await session.async_request_status()

    assert connect.await_count == 2
    assert session.receive_timeouts[-1]["messages_before_timeout"] == 0
    assert session.fast_recoveries == 0
    await session.async_close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("timeout_during_read", "remaining_times", "expected_backoffs"),
    [(False, [], 0), (True, [1.5], 0), (True, [4.0, 0.5], 1)],
    ids=["prior-receipt-only", "short-before-backoff", "short-after-backoff"],
)
async def test_final_reconnect_needs_a_new_silent_read_and_remaining_time(
    timeout_during_read, remaining_times, expected_backoffs
) -> None:
    session = socket.WeberCloudSession(
        FakeHass(), FakeCloudClient(), APPLIANCE_ID, subscribe_delay=0
    )
    session.receive_timeouts = [{"messages_before_timeout": 0}]

    async def time_out() -> None:
        if timeout_during_read:
            session.receive_timeouts.append({"messages_before_timeout": 0})
        raise TimeoutError

    deadline = 30.0
    clock = MagicMock()
    clock.time.side_effect = [deadline - remaining for remaining in remaining_times]
    with (
        patch.object(session, "_async_request_status_once", side_effect=time_out) as request,
        patch.object(socket.asyncio, "get_running_loop", return_value=clock),
        patch.object(socket.asyncio, "sleep", new_callable=AsyncMock) as backoff,
        pytest.raises(TimeoutError),
    ):
        await session._async_recover_status(deadline)

    request.assert_awaited_once()
    assert backoff.await_count == expected_backoffs
    assert session.fast_recoveries == 0


@pytest.mark.asyncio
async def test_request_deadline_during_recovery_is_recorded() -> None:
    first = FakeConnection([routed(0x80), ConnectionResetError("socket closed")])
    gate = asyncio.Event()
    connect_calls = 0

    async def stalled_connect(*_args: object, **_kwargs: object) -> FakeConnection:
        nonlocal connect_calls
        connect_calls += 1
        if connect_calls == 1:
            return first
        await gate.wait()
        return FakeConnection([routed(0x80)])

    session = socket.WeberCloudSession(
        FakeHass(),
        FakeCloudClient(),
        APPLIANCE_ID,
        timeout=0.005,
        request_timeout=0.3,
        subscribe_delay=0,
    )
    with (
        patch.object(socket.ssl, "create_default_context", return_value=object()),
        patch.object(socket, "connect", AsyncMock(side_effect=stalled_connect)) as connect,
    ):
        await session.async_request_status()
        with pytest.raises(TimeoutError):
            await session.async_request_status()

    assert connect.await_count == 2
    assert session.last_failure_phase == "request_window_timeout"


@pytest.mark.asyncio
async def test_listen_recovery_deadline_is_recorded() -> None:
    connection = FakeConnection([ConnectionResetError()])
    session = socket.WeberCloudSession(
        FakeHass(),
        FakeCloudClient(),
        APPLIANCE_ID,
        request_timeout=0.02,
    )
    session._connection = connection  # type: ignore[assignment]
    gate = asyncio.Event()

    async def stalled_recovery(_deadline: float) -> dict[str, object]:
        await gate.wait()
        return {"kind": "cook_session_status"}

    with patch.object(session, "_async_recover_status", AsyncMock(side_effect=stalled_recovery)):
        with pytest.raises(TimeoutError):
            await session._async_listen_until_poll(0.1, MagicMock())

    assert session.last_failure_phase == "recovery_window_timeout"


@pytest.mark.asyncio
async def test_listen_recovery_timeout_before_deadline_is_propagated() -> None:
    class UnexpiredWindow:
        async def __aenter__(self) -> UnexpiredWindow:
            return self

        async def __aexit__(self, *_args: object) -> bool:
            return False

        def expired(self) -> bool:
            return False

        def when(self) -> float:
            return asyncio.get_running_loop().time() + 1

    connection = FakeConnection([ConnectionResetError()])
    session = socket.WeberCloudSession(
        FakeHass(),
        FakeCloudClient(),
        APPLIANCE_ID,
        request_timeout=0.02,
    )
    session._connection = connection  # type: ignore[assignment]
    with (
        patch.object(socket.asyncio, "timeout_at", return_value=UnexpiredWindow()),
        patch.object(
            session,
            "_async_recover_status",
            AsyncMock(side_effect=TimeoutError("recovery failed")),
        ),
        pytest.raises(TimeoutError, match="recovery failed"),
    ):
        await session._async_listen_until_poll(0.1, MagicMock())

    assert session.last_failure_phase != "recovery_window_timeout"


@pytest.mark.asyncio
async def test_quiet_listener_window_does_not_trigger_recovery() -> None:
    connection = FakeConnection([None])
    session = socket.WeberCloudSession(
        FakeHass(),
        FakeCloudClient(),
        APPLIANCE_ID,
        timeout=0.001,
        request_timeout=1.0,
    )
    session._connection = connection  # type: ignore[assignment]
    session.last_failure_phase = "status_window_timeout"

    with patch.object(session, "_async_recover_status", AsyncMock()) as recover:
        await session._async_listen_until_poll(0.01, MagicMock())

    recover.assert_not_awaited()
    assert session.last_failure_phase == "status_window_timeout"


@pytest.mark.asyncio
async def test_empty_timeout_error_has_actionable_diagnostics() -> None:
    session = socket.WeberCloudSession(FakeHass(), FakeCloudClient(), APPLIANCE_ID)
    errors: list[str] = []
    with patch.object(session, "async_request_status", AsyncMock(side_effect=TimeoutError)):
        task = asyncio.create_task(session.async_run(MagicMock(), errors.append))
        for _ in range(20):
            if errors:
                break
            await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert session.last_error_type == "TimeoutError"
    assert "TimeoutError" in errors[0]
    assert "deadline" in errors[0]


@pytest.mark.asyncio
async def test_wake_network_failure_still_allows_websocket_status() -> None:
    cloud = FakeCloudClient()
    cloud.wake_messaging = MagicMock(side_effect=OSError("wake unavailable"))
    connection = FakeConnection([routed(0x80)])
    session = socket.WeberCloudSession(FakeHass(), cloud, APPLIANCE_ID, subscribe_delay=0)
    with patch.object(socket, "connect", AsyncMock(return_value=connection)):
        status = await session.async_request_status()
    assert status["kind"] == "cook_session_status"
    assert session.socket_connections == 1
    await session.async_close()


@pytest.mark.asyncio
async def test_upgrade_server_failure_preserves_original_exception() -> None:
    session = socket.WeberCloudSession(FakeHass(), FakeCloudClient(), APPLIANCE_ID)
    error = socket.InvalidStatus(SimpleNamespace(status_code=503))
    with patch.object(socket, "connect", AsyncMock(side_effect=error)):
        with pytest.raises(socket.InvalidStatus) as raised:
            await session._async_connect()
    assert raised.value is error
    assert session._connection is None
    assert session.socket_connections == 0


@pytest.mark.asyncio
async def test_close_failure_still_clears_connection_and_subscription() -> None:
    session = socket.WeberCloudSession(FakeHass(), FakeCloudClient(), APPLIANCE_ID)
    connection = FakeConnection()
    connection.close = AsyncMock(side_effect=OSError("already disconnected"))
    session._connection = connection
    session._subscribed = True
    await session.async_close()
    assert session._connection is None
    assert not session._subscribed
    assert session._closed


@pytest.mark.asyncio
async def test_subscription_pacing_and_unrecognized_frame_before_status() -> None:
    connection = FakeConnection([routed(0x82), routed(0x80)])
    session = socket.WeberCloudSession(FakeHass(), FakeCloudClient(), APPLIANCE_ID)
    with (
        patch.object(socket, "connect", AsyncMock(return_value=connection)),
        patch.object(socket.asyncio, "sleep", AsyncMock()) as sleep,
    ):
        status = await session.async_request_status()
    assert status["kind"] == "cook_session_status"
    assert session.received_types == [0x82, 0x80]
    assert_telemetry_requests(connection)
    assert sleep.await_count == len(connection.sent)
    assert all(call.args == (0.05,) for call in sleep.await_args_list)
    await session.async_close()


@pytest.mark.asyncio
async def test_run_cancellation_during_request_closes_session() -> None:
    session = socket.WeberCloudSession(FakeHass(), FakeCloudClient(), APPLIANCE_ID)
    statuses, errors = MagicMock(), MagicMock()
    with patch.object(
        session, "async_request_status", AsyncMock(side_effect=asyncio.CancelledError)
    ):
        with pytest.raises(asyncio.CancelledError):
            await session.async_run(statuses, errors)
    statuses.assert_not_called()
    errors.assert_not_called()
    assert session._closed


@pytest.mark.asyncio
async def test_run_delay_timeout_retries_then_honors_close() -> None:
    session = socket.WeberCloudSession(FakeHass(), FakeCloudClient(), APPLIANCE_ID)
    statuses = []

    def publish(status: dict[str, object]) -> None:
        statuses.append(status)
        if len(statuses) == 2:
            session._closed = True
            session.async_wake()

    with (
        patch.object(socket, "STATUS_INTERVAL", 0),
        patch.object(session, "async_request_status", AsyncMock(return_value={"ok": True})) as poll,
    ):
        await session.async_run(publish, MagicMock())
    assert statuses == [{"ok": True}, {"ok": True}]
    assert poll.await_count == 2
    assert session._closed


@pytest.mark.asyncio
async def test_run_recovers_after_backoff_without_manual_wake() -> None:
    session = socket.WeberCloudSession(FakeHass(), FakeCloudClient(), APPLIANCE_ID)
    statuses, errors = [], []

    def publish(status: dict[str, object]) -> None:
        statuses.append(status)
        session._closed = True

    with (
        patch.object(socket, "RECONNECT_DELAYS", (0.01,)),
        patch.object(
            session,
            "async_request_status",
            AsyncMock(side_effect=[OSError("offline"), {"ok": True}]),
        ) as poll,
    ):
        await asyncio.wait_for(session.async_run(publish, errors.append), timeout=1)
    assert statuses == [{"ok": True}]
    assert len(errors) == 1
    assert poll.await_count == 2
