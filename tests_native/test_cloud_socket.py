"""Persistent asynchronous companion WebSocket contracts."""

from __future__ import annotations

import asyncio
import math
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
    size = len(value)
    length = bytes([size]) if size < 255 else b"\xff" + size.to_bytes(2, "little")
    return bytes([tag]) + length + value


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


async def read_once(session: socket.WeberCloudSession) -> dict:
    """Send the reads that are due and return the next cook report."""

    async with asyncio.timeout(1):
        if session._subscribed:
            await session._async_send_status_read()
            await session._async_send_cook_read()
        else:
            await session._async_subscribe()
        return await session._async_receive_status(await session._async_connect())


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
        FakeHass(), FakeCloudClient(), APPLIANCE_ID, message_version=saved, send_spacing=0
    )
    session._connection = connection
    await read_once(session)
    await read_once(session)
    assert assert_telemetry_requests(connection) == [0x05, 0x0E, 0x07, 0x07, 0x05]
    assert {socket.decode_routed_message(frame).message_version for frame in connection.sent} == {
        expected
    }


@pytest.mark.asyncio
async def test_a_target_refusal_is_not_counted_as_a_status_rejection() -> None:
    session = socket.WeberCloudSession(
        FakeHass(), FakeCloudClient(), APPLIANCE_ID, message_version=11, send_spacing=0
    )
    session._connection = FakeConnection(
        [routed_version(0x80, 11), *[routed_version(0x87, 11, tlv(0, b"\x00"))] * 2]
    )
    await read_once(session)
    with patch.object(session._probe_targets, "refused", side_effect=[True, False]):
        with pytest.raises(socket.WeberCloudRequestRejected):
            await read_once(session)
    assert session.message_version == 10


@pytest.mark.asyncio
async def test_refused_version_gets_one_full_subscription_on_the_next_status_turn() -> None:
    connection = FakeConnection([routed_version(0x87, 9, tlv(0, b"\x00"))])
    session = socket.WeberCloudSession(
        FakeHass(), FakeCloudClient(), APPLIANCE_ID, message_version=9, send_spacing=0
    )
    session._connection = connection
    with pytest.raises(socket.WeberCloudRequestRejected):
        await read_once(session)
    assert assert_telemetry_requests(connection) == [0x05, 0x0E, 0x07]
    connection.sent.clear()
    await session._async_send_status_read()
    assert assert_telemetry_requests(connection) == [0x05, 0x0E, 0x07]
    assert {socket.decode_routed_message(frame).message_version for frame in connection.sent} == {
        10
    }
    assert session.subscription_renewals == 1


@pytest.mark.asyncio
async def test_both_unconfirmed_versions_retry_and_success_keeps_working_version() -> None:
    session = socket.WeberCloudSession(
        FakeHass(), FakeCloudClient(), APPLIANCE_ID, message_version=9, send_spacing=0
    )
    for expected_version, reply in [(9, 0x87), (10, 0x87), (9, 0x80), (9, 0x87)]:
        assert session.message_version == expected_version
        frame = routed_version(reply, expected_version, tlv(0, b"\x00") if reply == 0x87 else b"")
        session._connection = FakeConnection([frame])
        if reply == 0x87:
            with pytest.raises(socket.WeberCloudRequestRejected):
                await read_once(session)
        else:
            await read_once(session)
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
        send_spacing=0,
    )
    with patch.object(socket, "connect", AsyncMock(return_value=connection)) as connect:
        first = await read_once(session)
        initial_count = len(connection.sent)
        second = await read_once(session)

    assert first["kind"] == "cook_session_status"
    assert second["kind"] == "cook_session_status"
    types = assert_telemetry_requests(connection)
    assert types[:initial_count] == [0x05, 0x0E, 0x07]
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
        send_spacing=0,
    )
    with patch.object(socket, "connect", AsyncMock(return_value=connection)):
        status = await read_once(session)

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
        send_spacing=0,
    )
    with patch.object(socket, "connect", AsyncMock(return_value=connection)):
        statuses = [await read_once(session) for _ in range(7)]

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
        send_spacing=0,
    )
    with patch.object(socket, "connect", AsyncMock(return_value=connection)):
        first = await read_once(session)
        second = await read_once(session)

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
        send_spacing=0,
    )
    with patch.object(socket, "connect", AsyncMock(return_value=connection)):
        valid = await read_once(session)
        wrong_width = await read_once(session)
        duplicate = await read_once(session)
        reserved = await read_once(session)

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
        send_spacing=0,
    )
    with patch.object(socket, "connect", AsyncMock(return_value=connection)):
        await read_once(session)
        offline = await read_once(session)
        after_offline = await read_once(session)

    assert "fuel_level" not in offline
    assert "fuel_percent" not in offline
    assert "fuel_level" not in after_offline
    await session.async_close()


@pytest.mark.parametrize("nested_tag", [None, 4, 5, 6, 7])
async def test_incomplete_cook_status_cannot_replace_live_snapshot(nested_tag):
    broken = tlv(1, b"\x00") + bytes((10, 2, 1))
    payload = broken if nested_tag is None else tlv(nested_tag, broken)
    connection = FakeConnection([routed(0x80, payload), routed(0x80, tlv(3, b"\x01"))])
    session = socket.WeberCloudSession(FakeHass(), FakeCloudClient(), APPLIANCE_ID, send_spacing=0)
    with (
        patch.object(socket, "connect", AsyncMock(return_value=connection)) as connect,
        patch.object(session._probe_targets, "apply") as apply,
    ):
        assert (await read_once(session))["cook_mode_value"] == 1
        apply.assert_called_once()
        connect.assert_awaited_once()
    assert session.malformed_cook_statuses == 1
    assert session.received_cook_statuses == 2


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
        FakeHass(), FakeCloudClient(), APPLIANCE_ID, timeout=0.02, send_spacing=0
    )
    with patch.object(socket, "connect", AsyncMock(side_effect=[first, replacement])):
        await read_once(session)
        await session._async_close_connection()
        with pytest.raises(TimeoutError):
            await read_once(session)
        assert session.duplicate_cook_statuses == 1
        # A new tick, different data on the same tick and a reboot remain usable.
        for frame in (report(1, 121), report(1, 121, 2), report(2, 1)):
            replacement.responses.append(frame)
            assert (await session._async_receive_status(session._connection))[
                "kind"
            ] == "cook_session_status"
        # Unclocked frames remain readable without advancing the device clock.
        replacement.responses.extend((routed(0x80), routed(0x80), report(2, 2)))
        for _ in range(3):
            await session._async_receive_status(session._connection)
        assert not replacement.responses
        # A legacy controller with no clock remains readable.
        legacy = socket.WeberCloudSession(FakeHass(), FakeCloudClient(), APPLIANCE_ID)
        legacy_connection = FakeConnection([routed(0x80), routed(0x80)])
        for _ in range(2):
            assert (await legacy._async_receive_status(legacy_connection))[
                "kind"
            ] == "cook_session_status"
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
        send_spacing=0,
    )
    with patch.object(socket, "connect", AsyncMock(return_value=connection)):
        valid = await read_once(session)
        await read_once(session)

    assert session.ignored_messages == 1
    assert valid["battery_level"] == 64
    assert valid["fuel_level"] == "low"
    assert session._appliance_status["battery_level"] == 64
    assert session._appliance_status["fuel_level"] == "low"
    assert session.fuel_level_reports == 1
    assert session.fuel_level_code_counts["5"] == 1
    assert session.fuel_level_invalid_field_count == 0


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
        send_spacing=0,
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
        send_spacing=0,
    )
    with pytest.raises(TimeoutError):
        await read_once(session)
    await asyncio.wait_for(hass.wake_started.wait(), timeout=0.1)

    with pytest.raises(TimeoutError):
        await read_once(session)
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
async def test_recovery_timer_waits_for_fresh_cook_status() -> None:
    connection = FakeConnection([routed(0x83, tlv(1, bytes([64]))), None])
    session = socket.WeberCloudSession(
        FakeHass(), FakeCloudClient(), APPLIANCE_ID, timeout=0.01, send_spacing=0
    )
    with patch.object(socket, "connect", AsyncMock(return_value=connection)):
        await session._async_connect()
        session._recovery_started_at = 10.0
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.01):
                await session._async_receive_status(session._connection)
        assert session.last_recovery_seconds is None
        assert session.max_recovery_seconds is None

        connection.responses.append(routed(0x80))
        with patch.object(socket.time, "monotonic", return_value=25.0):
            status = await session._async_receive_status(session._connection)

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
        send_spacing=0,
    )
    with patch.object(socket, "connect", AsyncMock(side_effect=[first, second])):
        before_reconnect = await read_once(session)
        await session._async_close_connection()
        after_reconnect = await read_once(session)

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
    connection = FakeConnection(["text", routed(0x87, tlv(0, b"\x00"))])
    session = socket.WeberCloudSession(
        FakeHass(),  # type: ignore[arg-type]
        FakeCloudClient(),
        APPLIANCE_ID,
        timeout=0.1,
        send_spacing=0,
    )
    with patch.object(socket, "connect", AsyncMock(return_value=connection)) as connect:
        with pytest.raises(socket.WeberCloudSocketError, match="rejected"):
            await read_once(session)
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
        send_spacing=0,
    )
    with patch.object(socket, "connect", AsyncMock(return_value=connection)) as connect:
        assert (await read_once(session))["kind"] == "cook_session_status"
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
        send_spacing=0,
    )

    with patch.object(socket, "connect", AsyncMock()) as connect:
        with pytest.raises(socket.WeberCloudCredentialError, match="rejected"):
            await read_once(session)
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
        send_spacing=0,
    )
    with patch.object(socket, "connect", AsyncMock()) as connect:
        with pytest.raises(socket.WeberCloudCredentialError, match="rejected"):
            await read_once(session)
    connect.assert_not_awaited()

    cloud = FakeCloudClient()
    session = socket.WeberCloudSession(
        FakeHass(),  # type: ignore[arg-type]
        cloud,
        APPLIANCE_ID,
        timeout=0.1,
        send_spacing=0,
    )
    forbidden_upgrade = socket.InvalidStatus(SimpleNamespace(status_code=403))
    with patch.object(socket, "connect", AsyncMock(side_effect=forbidden_upgrade)) as connect:
        with pytest.raises(socket.WeberCloudCredentialError, match="rejected"):
            await read_once(session)
    connect.assert_awaited_once()


@pytest.mark.asyncio
async def test_revoked_bearer_token_is_replaced_once_before_reporting_rejection() -> None:
    def session_for(cloud: FakeCloudClient) -> socket.WeberCloudSession:
        return socket.WeberCloudSession(
            FakeHass(), cloud, APPLIANCE_ID, timeout=0.1, send_spacing=0
        )

    unauthorized = socket.InvalidStatus(SimpleNamespace(status_code=401))
    cloud = FakeCloudClient()
    connection = FakeConnection([routed(0x80)])
    with patch.object(
        socket, "connect", AsyncMock(side_effect=[unauthorized, connection])
    ) as connect:
        await read_once(session_for(cloud))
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
                await read_once(session_for(FakeCloudClient()))
        assert connect.await_count == 2

    cloud = FakeCloudClient()
    cloud.authenticate = MagicMock(side_effect=WeberCloudAuthError("HTTP 403"))
    with patch.object(socket, "connect", AsyncMock(side_effect=unauthorized)) as connect:
        with pytest.raises(socket.WeberCloudCredentialError, match="rejected"):
            await read_once(session_for(cloud))
    connect.assert_awaited_once()


@pytest.mark.asyncio
async def test_slow_relay_check_does_not_hide_a_rejected_credential() -> None:
    class SlowRelayHass(FakeHass):
        async def async_add_executor_job(self, target: object, *args: object) -> object:
            if target == cloud.wake_messaging:
                await asyncio.sleep(0.12)
                raise TimeoutError
            return await super().async_add_executor_job(target, *args)

    cloud = FakeCloudClient()
    session = socket.WeberCloudSession(
        SlowRelayHass(), cloud, APPLIANCE_ID, timeout=0.1, request_timeout=0.2, send_spacing=0
    )
    unauthorized = socket.InvalidStatus(SimpleNamespace(status_code=401))
    with patch.object(socket, "connect", AsyncMock(side_effect=unauthorized)) as connect:
        with pytest.raises(socket.WeberCloudCredentialError, match="rejected"):
            await session._async_send_reads(session._async_subscribe)
    assert connect.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("second", ["accepted", "wake refused", "socket refused"])
async def test_token_refused_by_the_relay_check_is_replaced_once(second: str) -> None:
    cloud = FakeCloudClient()
    cloud.authenticate = MagicMock(return_value="fresh-token")
    refused = WeberCloudTokenError("Weber cloud returned HTTP 401")
    cloud.wake_messaging = MagicMock(
        side_effect=[refused, refused if second == "wake refused" else "online"]
    )
    session = socket.WeberCloudSession(FakeHass(), cloud, APPLIANCE_ID, timeout=0.1, send_spacing=0)
    unauthorized = socket.InvalidStatus(SimpleNamespace(status_code=401))
    upgrade = unauthorized if second == "socket refused" else FakeConnection([routed(0x80)])
    with patch.object(socket, "connect", AsyncMock(side_effect=[upgrade])) as connect:
        if second == "accepted":
            await read_once(session)
        else:
            with pytest.raises(socket.WeberCloudCredentialError, match="rejected"):
                await read_once(session)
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
        send_spacing=0,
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
        FakeHass(), FakeCloudClient(), APPLIANCE_ID, timeout=0.1, send_spacing=0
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
        send_spacing=0,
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
async def test_wake_network_failure_still_allows_websocket_status() -> None:
    cloud = FakeCloudClient()
    cloud.wake_messaging = MagicMock(side_effect=OSError("wake unavailable"))
    connection = FakeConnection([routed(0x80)])
    session = socket.WeberCloudSession(FakeHass(), cloud, APPLIANCE_ID, send_spacing=0)
    with patch.object(socket, "connect", AsyncMock(return_value=connection)):
        status = await read_once(session)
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
        patch.object(session, "async_space_sends", AsyncMock()) as space,
    ):
        status = await read_once(session)
    assert status["kind"] == "cook_session_status"
    assert session.received_types == [0x82, 0x80]
    assert_telemetry_requests(connection)
    assert space.await_count == len(connection.sent)
    await session.async_close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [0x05, 0x07])
async def test_an_unanswered_read_retries_at_the_original_deadline(kind) -> None:
    connection = FakeConnection()
    session = socket.WeberCloudSession(FakeHass(), FakeCloudClient(), APPLIANCE_ID, send_spacing=0)
    session._connection = connection
    loop = asyncio.get_running_loop()
    now = math.nextafter(128.0, 0.0, steps=3)
    deadline = now + 10
    assert deadline - now < 10
    async with session.extra_status_reads():
        with patch.object(loop, "time", return_value=now) as clock:
            await session._async_read_open_socket(kind)
            clock.return_value = math.nextafter(deadline, 0.0)
            await session._async_read_open_socket(kind)
            assert len(connection.sent) == 1
            clock.return_value = deadline
            await session._async_read_open_socket(kind)
            assert len(connection.sent) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("now", [100.0, math.nextafter(128.0, 0.0, steps=3)])
async def test_two_pushed_reports_cannot_shorten_the_interval_between_cook_reads(now) -> None:
    connection = FakeConnection([routed(0x80) for _ in range(3)])
    session = socket.WeberCloudSession(FakeHass(), FakeCloudClient(), APPLIANCE_ID, send_spacing=0)
    session._connection = connection
    session._answer_delays.extend([0.2] * 3)
    loop = asyncio.get_running_loop()
    async with session.extra_status_reads():
        with patch.object(loop, "time", return_value=now) as clock:
            await session.async_request_cook_report()
            # First the expected answer, then two independent reports. By
            # second eight even the last push is more than five seconds old.
            for offset in (0.2, 1, 2):
                clock.return_value = now + offset
                await session._async_receive_status(connection)
            clock.return_value = now + 8
            await session.async_request_cook_report()
            assert len(connection.sent) == 1
            clock.return_value = now + 10
            await session.async_request_cook_report()
            assert len(connection.sent) == 2
