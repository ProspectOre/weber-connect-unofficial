"""Cloud behavior over minutes of hub silence, run on a virtual clock."""

from __future__ import annotations

import asyncio
import selectors
from collections import Counter
from collections.abc import Callable, Coroutine, Sequence
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from websockets.exceptions import ConnectionClosed

from custom_components.weber_connect import weber_cloud_socket as socket
from tests_native.test_cloud_socket import (
    APPLIANCE_ID,
    FakeCloudClient,
    FakeHass,
    routed,
    routed_version,
    tlv,
)


class _InstantSelector(selectors.DefaultSelector):
    """Advance the owning loop's clock instead of waiting."""

    loop: _VirtualLoop

    def select(self, timeout: float | None = None) -> list[Any]:
        if timeout:
            self.loop.now += timeout
        return super().select(0)


class _VirtualLoop(asyncio.SelectorEventLoop):
    def __init__(self) -> None:
        self.now = 0.0
        selector = _InstantSelector()
        super().__init__(selector)
        selector.loop = self

    def time(self) -> float:
        return self.now


CONNECTED = routed(0x83, tlv(4, b"\x03") + tlv(15, b"\x02"))
CONNECTING = routed(0x83, tlv(4, b"\x02") + tlv(15, b"\x02"))
Frame = bytes | Exception
Reply = Callable[[int, int], Sequence[bytes]]


class _Relay:
    """A relay that delivers frames only to the socket open at that moment."""

    def __init__(
        self,
        events: Sequence[float | tuple[float, Frame]],
        reply: Reply | None = None,
        fail_after: int | None = None,
        stall_after: int | None = None,
    ) -> None:
        self.loop = asyncio.get_running_loop()
        self.connected_at: list[float] = []
        self.sent: list[tuple[float, int, int]] = []
        self.current: _RelaySocket | None = None
        self.reply = reply
        self.fail_after = fail_after
        self.stall_after = stall_after
        for event in events:
            moment, item = event if isinstance(event, tuple) else (event, routed(0x80))
            self.loop.call_at(moment, self._deliver, item)

    def _deliver(self, item: Frame) -> None:
        if self.current is not None:
            self.current.queue.put_nowait(item)

    async def connect(self, *_args: object, **_kwargs: object) -> _RelaySocket:
        if self.fail_after is not None and len(self.connected_at) >= self.fail_after:
            raise TimeoutError("relay unavailable")
        self.connected_at.append(self.loop.time())
        self.current = _RelaySocket(self)
        return self.current


class _RelaySocket:
    def __init__(self, relay: _Relay) -> None:
        self.relay = relay
        self.queue: asyncio.Queue[Frame] = asyncio.Queue()

    async def send(self, data: bytes) -> None:
        relay = self.relay
        if relay.stall_after is not None and len(relay.sent) >= relay.stall_after:
            relay.stall_after = None
            await asyncio.Event().wait()
        message = socket.decode_routed_message(data)
        relay.sent.append((relay.loop.time(), message.type_value, message.message_version))
        if relay.reply is not None:
            for frame in relay.reply(message.type_value, message.message_version):
                relay.loop.call_later(0.2, relay._deliver, frame)

    async def recv(self) -> bytes:
        item = await self.queue.get()
        if isinstance(item, Exception):
            raise item
        return item

    async def close(self) -> None:
        if self.relay.current is self:
            self.relay.current = None


class _Run:
    def __init__(self) -> None:
        self.reports: list[float] = []
        self.errors: list[tuple[float, str]] = []
        self.cloud = FakeCloudClient()
        self.relay: _Relay
        self.session: socket.WeberCloudSession

    @property
    def error_times(self) -> list[float]:
        return [moment for moment, _message in self.errors]

    def reads(self, kind: int, after: float = 1) -> list[float]:
        return [
            moment for moment, sent, _version in self.relay.sent if sent == kind and moment > after
        ]


def _simulate(
    seconds: float,
    events: Sequence[float | tuple[float, Frame]] = (),
    during: Callable[[_Run], Coroutine[Any, Any, None]] | None = None,
    version: int = 10,
    publish: Callable[[_Run], None] = lambda _run: None,
    **relay_options: Any,
) -> _Run:
    run = _Run()

    async def main() -> None:
        loop = asyncio.get_running_loop()
        run.relay = _Relay(events, **relay_options)
        run.session = socket.WeberCloudSession(
            FakeHass(),
            run.cloud,
            APPLIANCE_ID,
            message_version=version,
            send_spacing=0,
        )
        # This harness measures cook-report cadence independently of partial updates.
        run.session.partial_callback = lambda _status: None

        def received(_status: dict[str, Any]) -> None:
            run.reports.append(loop.time())
            publish(run)

        with (
            patch.object(socket, "connect", run.relay.connect),
            patch.object(socket.ssl, "create_default_context", return_value=object()),
            patch.object(socket, "time", SimpleNamespace(monotonic=loop.time)),
        ):
            task = asyncio.create_task(
                run.session.async_run(
                    received, lambda error: run.errors.append((loop.time(), error))
                )
            )
            if during is not None:
                await during(run)
            await asyncio.sleep(seconds - loop.time())
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    with asyncio.Runner(loop_factory=_VirtualLoop) as runner:
        runner.run(main())
    return run


def _busiest_minute(run: _Run) -> int:
    times = [moment for moment, _kind, _version in run.relay.sent if moment > 5]
    return max(sum(first <= moment < first + 60 for moment in times) for first in times)


def _answers(kind: int, _version: int) -> list[bytes]:
    return {0x05: [routed(0x80)], 0x07: [CONNECTED]}.get(kind, [])


def _only_version(accepted: int, refusal: list[bytes]) -> Reply:
    def reply(kind: int, version: int) -> list[bytes]:
        if version != accepted:
            return refusal
        return [routed_version(0x80, version)] if kind == 0x05 else []

    return reply


@pytest.mark.parametrize("answers_settings", [True, False])
def test_hub_that_pushes_reports_is_not_asked_for_them(answers_settings: bool) -> None:
    def reply(kind: int, _version: int) -> list[bytes]:
        return [CONNECTED] if answers_settings and kind == 0x07 else []

    run = _simulate(295, [1 + 9.9 * n for n in range(30)], reply=reply)
    assert run.relay.connected_at == [0]
    assert run.errors == []
    assert len(run.reports) == 30
    assert run.reads(0x05) == []
    # If settings are silent, leave the first turn for a cook poll.
    # Each push arrives in time to cover it.
    cadence = 10 if answers_settings else 20
    assert run.reads(0x07) == list(range(cadence, 295, cadence))
    assert _busiest_minute(run) <= 8


def test_prompt_cook_replies_do_not_need_a_settings_or_capability_reply() -> None:
    run = _simulate(300, reply=lambda kind, _version: [routed(0x80)] if kind == 0x05 else [])
    assert run.relay.connected_at == [0]
    assert run.errors == []
    assert len(run.reports) == 30
    assert run.reports[:2] == pytest.approx([0.2, 10.2])
    assert run.reports[2:] == pytest.approx([20.4 + 10 * n for n in range(28)])
    assert len(run.reads(0x07)) == 14
    assert _busiest_minute(run) <= 10


def test_controller_that_only_answers_is_read_every_ten_seconds() -> None:
    run = _simulate(300, reply=_answers)
    assert run.relay.connected_at == [0]
    assert run.errors == []
    gaps = [later - earlier for earlier, later in zip(run.reports, run.reports[1:], strict=False)]
    assert max(gaps) == pytest.approx(10.2)


def test_long_silence_keeps_one_socket_the_normal_rate_and_every_report() -> None:
    # A hub can go quiet for about 17 minutes while still pushing a few reports.
    pushes = [1, 11, 21, 90, 300, 301, 640, 900, 1041, 1051, 1061]
    run = _simulate(1070, pushes)
    assert run.relay.connected_at == [0]
    assert run.reports == pushes
    assert _busiest_minute(run) <= 12
    assert run.session.receive_timeouts
    assert len(run.session.receive_timeouts) == 5
    assert run.session.last_failure_phase == "status_window_timeout"
    assert run.session.max_recovery_seconds == pytest.approx(640 - 331)


def test_silence_is_reported_when_the_last_reading_expires_and_repeated() -> None:
    run = _simulate(80, [1])
    assert run.error_times == pytest.approx([31, 46, 61, 76])
    assert all("No response before" in message for _moment, message in run.errors)
    assert run.session.error_kind == "connection"


def test_report_that_arrives_before_the_last_one_expires_is_not_a_failure() -> None:
    # Eleven of the fifteen late reports in one night came within 30 seconds.
    run = _simulate(60, [1, 11, 40, 50])
    assert run.reports == [1, 11, 40, 50]
    assert run.errors == []
    assert run.relay.connected_at == [0]
    assert len(run.session.receive_timeouts) == 1


def test_silence_diagnostics_describe_what_arrived() -> None:
    incomplete = routed(0x83, tlv(4, b"\x03") * 2 + tlv(15, b""))
    clocked = routed(0x80, tlv(9, bytes((1, 0, 0, 0))) + tlv(10, bytes((9,)) + bytes(7)))

    async def relay_is_online(run: _Run) -> None:
        run.cloud.wake_messaging = lambda _appliance_id: "online"  # type: ignore[method-assign]

    run = _simulate(
        20,
        [(1, clocked), (2, clocked), (3, incomplete), (4, routed(0x80, b"\xff"))],
        during=relay_is_online,
    )
    (row,) = run.session.receive_timeouts
    assert run.reports == [1]
    assert row["messages_before_timeout"] == 3
    assert row["message_types"] == [0x80, 0x83, 0x80]
    assert row["malformed_cook_statuses"] == row["duplicate_cook_statuses"] == 1
    assert row["cook_statuses_before_timeout"] == 2
    assert row["appliance_connections"] == [{"cloud": "invalid", "wifi": "invalid"}]
    assert row["socket_connections"] == 1
    assert row["relay_at_connect"]["state"] == "online"


@pytest.mark.parametrize("away", [(5.0, CONNECTING), (5.0, routed(0x83, tlv(4, b"\x01")))])
def test_returning_hub_is_asked_at_once_on_the_same_socket(away: tuple[float, bytes]) -> None:
    run = _simulate(9, [1, away, (7, CONNECTED), (8, CONNECTED)])
    assert run.reads(0x05) == [7]
    assert run.relay.connected_at == [0]


def test_hub_that_reports_status_but_no_cook_gets_no_extra_requests() -> None:
    run = _simulate(300, reply=lambda kind, _version: [CONNECTED] if kind == 0x07 else [])
    assert run.relay.connected_at == [0]
    assert run.error_times == pytest.approx([15 * n for n in range(1, 20)])
    assert _busiest_minute(run) == 12


@pytest.mark.parametrize("subscription_answer", [True, False])
def test_appliance_answer_after_silence_asks_for_a_cook_report(subscription_answer: bool) -> None:
    events: list[float | tuple[float, Frame]] = [1, (18, CONNECTED)]
    if subscription_answer:
        events.insert(0, (0.2, CONNECTED))
    run = _simulate(19, events)
    # A missed settings reply gives the cook poll priority. A connected
    # report after silence still prompts an immediate read on either path.
    assert run.reads(0x07) == ([10] if subscription_answer else [])
    assert run.reads(0x05) == [11, 18]


@pytest.mark.parametrize("failure", [TimeoutError("lost"), ConnectionClosed(None, None)])
def test_failed_socket_is_replaced_at_once(failure: Exception) -> None:
    run = _simulate(40, [1, 11, (15, failure), 16, 26, 36])
    assert run.relay.connected_at == [0, 15]
    assert run.reports == [1, 11, 16, 26, 36]
    assert run.errors == []
    assert run.session.fast_recoveries == 1


@pytest.mark.parametrize(
    ("known", "access"),
    [
        (True, socket.ControlAccess.READ_ONLY),
        (False, socket.ControlAccess.READ_ONLY),
        (False, socket.ControlAccess.CONTROLS),
        (True, socket.ControlAccess.CONTROLS),
    ],
)
def test_lost_subscription_replies_after_reconnect_retry_like_a_new_socket(known, access):
    async def configure(run: _Run) -> None:
        run.session.controls.access = access
        run.session._known_to_answer = known

    fresh = _simulate(31, during=configure)
    recovered = _simulate(35, [1, (4, OSError("lost"))], during=configure)
    assert recovered.relay.connected_at == [0, 4]
    assert recovered.reads(0x05, after=4)[0] == 14
    assert [
        (t - 4, kind, version) for t, kind, version in recovered.relay.sent if t >= 4
    ] == fresh.relay.sent
    # Losing the connection neither refreshes nor discards the previous reading.
    assert recovered.error_times == [34]


def test_socket_that_keeps_failing_backs_off_until_one_lasts() -> None:
    events: list[float | tuple[float, Frame]] = [1]
    lost = [2.0, 3.0, 5.0, 8.0, 14.0]
    for moment in lost:
        events += [moment - 0.1, (moment, OSError("lost"))]
    # The socket opened at 24 seconds lasts, so its loss starts over.
    events += [25, 35, (40, OSError("lost"))]
    run = _simulate(45, events)
    assert run.relay.connected_at == [0, 2, 4, 7, 13, 24, 40]
    assert run.error_times == [3, 5, 8, 14]
    assert run.session.fast_recoveries == 1


def test_unreachable_relay_is_retried_every_ten_seconds_at_most() -> None:
    run = _simulate(120, [1, (5, OSError("lost"))], fail_after=1)
    assert run.relay.connected_at == [0]
    waits = [b - a for a, b in zip(run.error_times, run.error_times[1:], strict=False)]
    assert waits[:4] == pytest.approx([1, 2, 5, 10])
    assert waits[4:] == pytest.approx([10] * len(waits[4:]))
    assert run.session.last_failure_phase == "connect"


@pytest.mark.parametrize(("settings_answer", "first_poll"), [(True, 10), (False, 11)])
def test_send_that_never_completes_replaces_the_socket(
    settings_answer: bool, first_poll: int
) -> None:
    events: list[float | tuple[float, Frame]] = [1, 11, 21, 31, 42, 52]
    if settings_answer:
        events.insert(0, (0.2, CONNECTED))
    run = _simulate(60, events, stall_after=len(socket.SUBSCRIPTION_READS))
    assert run.relay.connected_at == [0, first_poll + 30]
    assert run.session.last_failure_phase == "request_window_timeout"
    assert run.reports == [1, 42, 52]


@pytest.mark.parametrize("when", [4, 10])
def test_wake_reads_at_once_on_the_same_socket(when: int) -> None:
    async def wake(run: _Run) -> None:
        await asyncio.sleep(when)
        run.session.async_wake()

    run = _simulate(when + 1, [1], during=wake)
    assert run.reads(0x07) == [when]
    assert run.reads(0x05) == [when]
    assert run.relay.connected_at == [0]


def test_wake_during_a_read_is_not_lost() -> None:
    async def wake(run: _Run) -> None:
        await asyncio.sleep(9)
        send = run.session._async_send_status_read

        async def send_then_wake() -> None:
            await send()
            if len(run.reads(0x07)) == 1:
                run.session.async_wake()

        run.session._async_send_status_read = send_then_wake  # type: ignore[method-assign]

    run = _simulate(12, [1, 9], during=wake)
    assert run.reads(0x07) == [10, 10]
    assert run.reads(0x05) == [10]


def test_close_ends_a_quiet_wait() -> None:
    async def close(run: _Run) -> None:
        await asyncio.sleep(4)
        await run.session.async_close()

    run = _simulate(30, [1, 12], during=close)
    assert run.reports == [1]
    assert run.reads(0x07) == []
    assert run.relay.current is None


def test_expiring_token_opens_one_new_socket() -> None:
    async def expire(run: _Run) -> None:
        await asyncio.sleep(12)
        run.cloud.refresh_required = True

    run = _simulate(30, [1, 11, 21, 29], during=expire)
    assert run.relay.connected_at == [0, 20]
    assert run.reports == [1, 11, 21, 29]
    assert run.errors == []
    assert run.cloud.token_calls == 2


def test_earlier_outage_does_not_delay_a_retry_after_a_token_change() -> None:
    async def expire(run: _Run) -> None:
        await asyncio.sleep(16)
        run.cloud.refresh_required = True

    lost = OSError("lost")
    run = _simulate(40, [(0.5, lost), (2, lost), 5, 15], during=expire, fail_after=3)
    assert run.relay.connected_at == [0, 1.5, 4]
    # The socket that worked for 20 seconds starts the delays over.
    assert run.error_times == [0.5, 2, 24, 25, 27, 32]


def test_socket_opened_for_a_new_token_can_be_replaced_at_once() -> None:
    async def expire(run: _Run) -> None:
        await asyncio.sleep(14)
        run.cloud.refresh_required = True

    lost = OSError("lost")
    run = _simulate(30, [1, (2, lost), 3, 13, 23, (24, lost), 25], during=expire)
    assert run.relay.connected_at == [0, 2, 22, 24]
    assert run.reports == [1, 3, 13, 23, 25]
    assert run.errors == []


def test_report_that_cannot_be_published_keeps_the_socket() -> None:
    def publish(run: _Run) -> None:
        if len(run.reports) == 1:
            raise OSError("status processing failed")

    run = _simulate(15, [1, 11], publish=publish)
    assert run.relay.connected_at == [0]
    assert run.reports == [1, 11]
    assert run.errors == [(1, "Weber Cloud connection failed (OSError): status processing failed")]


UNSUPPORTED = tlv(0, b"\x00")
CANNOT_ANSWER_NOW = tlv(0, b"\x01")


@pytest.mark.parametrize("named", [10, 11])
def test_a_refused_version_is_replaced_at_once_by_the_one_the_device_names(named: int) -> None:
    run = _simulate(
        60,
        version=21 - named,
        reply=_only_version(named, [routed_version(0x87, named, UNSUPPORTED)]),
    )
    assert run.relay.connected_at == [0]
    assert run.errors == []
    assert run.reports[0] < 1
    assert run.session.message_version == named
    # Every read of the first round is refused, but the round is repeated once.
    assert run.session.subscription_renewals == 0
    assert {version for moment, _kind, version in run.relay.sent if moment > 1} == {named}


def test_a_device_that_names_another_version_each_time_is_not_asked_faster() -> None:
    run = _simulate(
        60,
        version=11,
        reply=lambda _kind, version: [routed_version(0x87, 21 - version, UNSUPPORTED)],
    )
    assert run.reports == []
    assert _busiest_minute(run) <= 60


@pytest.mark.parametrize("refusal", [CANNOT_ANSWER_NOW, tlv(0, b"\xff"), b""])
def test_a_refusal_for_another_reason_changes_nothing(refusal: bytes) -> None:
    events = [(1, routed_version(0x80, 11)), (3, routed_version(0x87, 11, refusal))]
    run = _simulate(15, events, version=11)
    assert run.errors == []
    assert run.relay.connected_at == [0]
    assert run.session.message_version == 11


def test_refusals_without_any_report_are_reported_as_silence() -> None:
    run = _simulate(25, reply=lambda _kind, _version: [routed(0x87, CANNOT_ANSWER_NOW)])
    assert [message for _moment, message in run.errors] == [
        "Weber Cloud connection failed (TimeoutError): No response before the connection deadline"
    ]


def test_other_read_version_is_tried_on_the_same_socket_after_silence() -> None:
    run = _simulate(100, version=11, reply=_only_version(10, []))
    assert run.relay.connected_at == [0]
    assert len(run.errors) == 1
    assert run.reports[0] < 21
    assert run.session.message_version == 10
    assert run.session.subscription_renewals == 1
    versions = Counter(version for moment, _kind, version in run.relay.sent if moment > 20.3)
    assert set(versions) == {10}


def test_two_unanswered_read_versions_keep_alternating() -> None:
    run = _simulate(120, version=11)
    assert {version for _moment, _kind, version in run.relay.sent} == {10, 11}
    assert run.relay.connected_at == [0]
    assert _busiest_minute(run) <= 18


def test_confirmed_read_version_survives_silence() -> None:
    run = _simulate(120, [(1, routed_version(0x80, 11))], version=11)
    assert {version for _moment, _kind, version in run.relay.sent} == {11}


def test_refused_reads_do_not_multiply_errors() -> None:
    run = _simulate(25, reply=lambda _kind, _version: [routed(0x87, UNSUPPORTED)])
    assert len([message for _moment, message in run.errors if "rejected" in message]) == 3
    assert run.relay.connected_at == [0]


def test_a_malformed_cook_reply_cannot_shorten_recovery_turns() -> None:
    # The late subscription leaves a 20-second turn. A good settings
    # reply after a damaged cook frame is insufficient to speed it up.
    run = _simulate(81, [21, (42, routed(0x80, b"\xff")), (62, CONNECTED)])
    assert run.reports == [21]
    assert run.reads(0x05) == [10, 40, 80]


@pytest.mark.parametrize(
    ("events", "ready"),
    [
        ([1, (7, routed(0x88))], True),
        ([1, (7, routed(0x88, b"\xff"))], False),
        ([1, (15.5, routed(0x88))], False),
        ([(0.2, routed(0x88)), 1, (7, routed(0x88))], False),
    ],
)
def test_only_an_expected_capability_answer_counts_as_activity(
    events: list[float | tuple[float, Frame]], ready: bool
) -> None:
    async def check(run: _Run) -> None:
        await asyncio.sleep(17)
        assert run.session.cook_commands_ready is ready
        await asyncio.sleep(15)
        assert not run.session.cook_commands_ready

    run = _simulate(33, events, during=check)
    assert run.reports == [1]
    assert run.error_times == [31]
