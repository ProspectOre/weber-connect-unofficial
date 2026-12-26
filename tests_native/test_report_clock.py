"""Clock ordering and socket-local readiness with simulated reports."""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.weber_connect import weber_cloud_socket as socket
from custom_components.weber_connect.report_clock import clock_is_newer
from tests_native.test_cloud_socket import (
    APPLIANCE_ID,
    FakeCloudClient,
    FakeConnection,
    FakeHass,
    routed,
    routed_version,
    tlv,
)


def clock_report(boot, uptime, mode=1, version=10):
    payload = tlv(3, bytes([mode]))
    if boot is not None:
        payload += tlv(9, boot.to_bytes(4, "little"))
    if uptime is not None:
        payload += tlv(10, uptime.to_bytes(8, "little"))
    return routed_version(0x80, version, payload)


@pytest.mark.asyncio
async def test_single_backward_reports_do_not_replace_clocked_state():
    connection = FakeConnection(
        [
            clock_report(4, 100),
            clock_report(4, 90, 2),
            clock_report(3, 900, 3),
            clock_report(4, 101, 5),
        ]
    )
    session = socket.WeberCloudSession(FakeHass(), FakeCloudClient(), APPLIANCE_ID)
    assert (await session._async_receive_status(connection))["cook_mode_value"] == 1
    assert (await session._async_receive_status(connection))["cook_mode_value"] == 5


@pytest.mark.asyncio
async def test_clock_rebaseline_on_a_higher_boot_only():
    connection = FakeConnection(
        [
            clock_report(1, 100),
            clock_report(2, 1, 2),
            clock_report(1, 101, 3),
            clock_report(2, 2, 4),
        ]
    )
    session = socket.WeberCloudSession(FakeHass(), FakeCloudClient(), APPLIANCE_ID)
    assert (await session._async_receive_status(connection))["cook_mode_value"] == 1
    assert (await session._async_receive_status(connection))["cook_mode_value"] == 2
    assert (await session._async_receive_status(connection))["cook_mode_value"] == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", [1, 2])
async def test_an_equal_tick_keeps_readings_alive_but_not_command_evidence(mode):
    first = clock_report(1, 10)
    again = socket.decode_routed_message(clock_report(1, 10, mode))
    resequenced = socket.encode_routed_message(
        again.source_id,
        again.target_id,
        again.sequence + 1,
        again.type_value,
        again.payload,
        message_version=again.message_version,
    )
    connection = FakeConnection([first, first, resequenced])
    session = socket.WeberCloudSession(FakeHass(), FakeCloudClient(), APPLIANCE_ID)
    await session._async_receive_status(connection)
    reading_at, evidence_at = session.cook_received_at, session.controls._report_at
    await asyncio.sleep(0.01)
    assert (await session._async_receive_status(connection))["cook_mode_value"] == mode
    assert session.duplicate_cook_statuses == 1
    assert session.cook_received_at > reading_at
    assert session.controls._report_at == evidence_at
    assert not session.controls._clock_advanced


@pytest.mark.asyncio
async def test_readiness_requires_version_confirmation_on_each_socket():
    first = FakeConnection([clock_report(1, 1)])
    second = FakeConnection([clock_report(1, 2, version=11), clock_report(1, 3)])
    session = socket.WeberCloudSession(FakeHass(), FakeCloudClient(), APPLIANCE_ID)
    with patch.object(socket, "connect", AsyncMock(side_effect=[first, second])):
        await session._async_connect()
        await session._async_receive_status(first)
        assert session.cook_commands_ready
        await session._async_close_connection()
        await session._async_connect()
        await session._async_receive_status(second)
        assert not session.cook_commands_ready
        await session._async_receive_status(second)
        assert session.cook_commands_ready


@pytest.mark.asyncio
async def test_report_age_starts_before_target_read_write():
    connection = FakeConnection([clock_report(1, 1)])
    session = socket.WeberCloudSession(FakeHass(), FakeCloudClient(), APPLIANCE_ID)
    received = []
    original = session.controls.receive_report

    def capture(report, **kwargs):
        received.append(kwargs["received_at"])
        original(report, **kwargs)

    async def stalled_read():
        await asyncio.sleep(0.02)

    start = asyncio.get_running_loop().time()
    with (
        patch.object(session, "_async_read_next_target", stalled_read),
        patch.object(session.controls, "receive_report", capture),
        patch.object(socket, "connect", AsyncMock(return_value=connection)),
        patch.object(socket.ssl, "create_default_context", return_value=object()),
    ):
        seen = []

        def publish(report):
            seen.append(report)
            session._closed = True

        await session._async_use_socket(publish, lambda _: None)
    assert seen and start <= received[0]


@pytest.mark.parametrize(
    ("clock", "previous", "expected"),
    [
        ((None, 2), (1, 1), False),
        ((1, None), (1, 1), False),
        ((1, 0), (1, 1), False),
        ((1, 2), (None, 1), False),
        ((1, 2), (1, 0), False),
        ((1, 2), (1, 1), True),
        ((1, 1), (1, 2), False),
        ((2, 1), (1, 100), True),
        ((1, 100), (2, 1), False),
        ((0, 1), (0xFFFFFFFF, 100), False),
        ((0x80000001, 1), (1, 1), True),
    ],
)
def test_clock_order(clock, previous, expected):
    assert clock_is_newer(*clock, *previous) is expected


@pytest.mark.asyncio
async def test_stalled_target_read_cannot_delay_publication():
    connection = FakeConnection([clock_report(1, 1)])
    session = socket.WeberCloudSession(FakeHass(), FakeCloudClient(), APPLIANCE_ID)

    async def delayed_first():
        assert published
        await asyncio.sleep(0.02)
        session._closed = True

    published = []

    with (
        patch.object(session, "_async_read_next_target", delayed_first),
        patch.object(socket, "connect", AsyncMock(return_value=connection)),
        patch.object(socket.ssl, "create_default_context", return_value=object()),
    ):
        await session._async_use_socket(published.append, lambda _: None)
    assert published[0]["cook_mode_value"] == 1


@pytest.mark.asyncio
async def test_restarted_uptime_rebaselines_readings_only_until_clock_catches_up():
    connection = FakeConnection(
        [
            clock_report(1, 100),
            clock_report(1, 20, 2),
            clock_report(1, 21, 3),
            clock_report(1, 101, 4),
        ]
    )
    session = socket.WeberCloudSession(FakeHass(), FakeCloudClient(), APPLIANCE_ID)
    await session._async_receive_status(connection)
    with patch.object(
        session.controls, "receive_report", wraps=session.controls.receive_report
    ) as receive:
        assert (await session._async_receive_status(connection))["cook_mode_value"] == 3
        assert receive.call_args.kwargs["readings_only"] is True
        assert (await session._async_receive_status(connection))["cook_mode_value"] == 4
        assert receive.call_args.kwargs["readings_only"] is False


@pytest.mark.asyncio
async def test_a_current_tick_between_late_reports_breaks_the_restart_sequence():
    connection = FakeConnection(
        [
            clock_report(1, 100),
            clock_report(1, 20, 2),
            clock_report(1, 100, 3),
            clock_report(1, 21, 4),
            clock_report(1, 22, 5),
        ]
    )
    session = socket.WeberCloudSession(FakeHass(), FakeCloudClient(), APPLIANCE_ID)
    await session._async_receive_status(connection)
    assert (await session._async_receive_status(connection))["cook_mode_value"] == 3
    assert (await session._async_receive_status(connection))["cook_mode_value"] == 5


@pytest.mark.asyncio
async def test_reconnect_keeps_read_version_without_command_approval():
    connection = FakeConnection([clock_report(1, 1, version=11)])
    session = socket.WeberCloudSession(
        FakeHass(), FakeCloudClient(), APPLIANCE_ID, message_version=11
    )
    with patch.object(socket, "connect", AsyncMock(return_value=connection)):
        await session._async_connect()
        await session._async_receive_status(connection)
        assert session.cook_commands_ready
        await session._async_close_connection()
        assert not session.cook_commands_ready
        session._use_alternate_version()
        assert session.message_version == 11


@pytest.mark.asyncio
async def test_duplicate_clock_fields_never_advance_the_baseline():
    malformed = socket.decode_routed_message(clock_report(99, 999, 2))
    torn_clock = routed(0x80, malformed.payload + tlv(9, (100).to_bytes(4, "little")))
    connection = FakeConnection([clock_report(1, 10), torn_clock, clock_report(1, 11, 3)])
    session = socket.WeberCloudSession(FakeHass(), FakeCloudClient(), APPLIANCE_ID)
    await session._async_receive_status(connection)
    with patch.object(
        session.controls, "receive_report", wraps=session.controls.receive_report
    ) as receive:
        await session._async_receive_status(connection)
        assert receive.call_args.kwargs["readings_only"] is True
        assert session._last_cook_clock == (1, 10)
        assert (await session._async_receive_status(connection))["cook_mode_value"] == 3
        assert receive.call_args.kwargs["readings_only"] is False


async def test_version_change_within_connection_cancels_approval():
    connection = FakeConnection([clock_report(1, 1), clock_report(1, 2, version=11)])
    session = socket.WeberCloudSession(FakeHass(), FakeCloudClient(), APPLIANCE_ID)
    session._connection = connection
    await session._async_receive_status(connection)
    assert session.cook_commands_ready
    session.controls.prepare_shutdown()
    await session._async_receive_status(connection)
    assert not session.cook_commands_ready
    assert not session.controls.shutdown_prepared
    # What the device supports is asked again, or its controls would stay missing.
    session.capabilities_received = True
    await session._async_receive_status(FakeConnection([clock_report(1, 3)]))
    await session._async_receive_status(FakeConnection([clock_report(1, 4, version=11)]))
    assert not session.capabilities_received
