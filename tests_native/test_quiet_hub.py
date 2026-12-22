"""Cloud behavior over minutes of hub silence, run on a virtual clock."""

from __future__ import annotations

import asyncio
import selectors
from collections.abc import Callable, Coroutine
from typing import Any
from unittest.mock import patch

import pytest

from custom_components.weber_connect import weber_cloud_socket as socket
from tests_native.test_cloud_socket import APPLIANCE_ID, FakeCloudClient, FakeHass, routed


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


class _Relay:
    """A relay that delivers hub pushes only to a socket open at that moment."""

    def __init__(
        self, pushes: list[float], losses: tuple[float, ...] = (), fail_after: int | None = None
    ) -> None:
        self.loop = asyncio.get_running_loop()
        self.connected_at: list[float] = []
        self.closed_at: list[float] = []
        self.sent: list[tuple[float, int]] = []
        self.current: _RelaySocket | None = None
        self.fail_after = fail_after
        for moment in pushes:
            self.loop.call_at(moment, self._deliver, routed(0x80))
        for moment in losses:
            self.loop.call_at(moment, self._deliver, ConnectionResetError("lost"))

    def _deliver(self, item: bytes | Exception) -> None:
        if self.current is not None:
            self.current.queue.put_nowait(item)

    async def connect(self, *_args: object, **_kwargs: object) -> _RelaySocket:
        if self.fail_after is not None and len(self.connected_at) >= self.fail_after:
            raise OSError("relay unavailable")
        self.connected_at.append(self.loop.time())
        self.current = _RelaySocket(self)
        return self.current


class _RelaySocket:
    def __init__(self, relay: _Relay) -> None:
        self.relay = relay
        self.queue: asyncio.Queue[bytes | Exception] = asyncio.Queue()

    async def send(self, data: bytes) -> None:
        kind = socket.decode_routed_message(data).type_value
        self.relay.sent.append((self.relay.loop.time(), kind))

    async def recv(self) -> bytes:
        item = await self.queue.get()
        if isinstance(item, Exception):
            raise item
        return item

    async def close(self) -> None:
        self.relay.closed_at.append(self.relay.loop.time())
        if self.relay.current is self:
            self.relay.current = None


class _Run:
    def __init__(self) -> None:
        self.reports: list[float] = []
        self.errors: list[float] = []
        self.relay: _Relay
        self.session: socket.WeberCloudSession


def _simulate(
    seconds: float,
    pushes: list[float],
    during: Callable[[_Run], Coroutine[Any, Any, None]] | None = None,
    **relay_options: Any,
) -> _Run:
    run = _Run()

    async def main() -> None:
        loop = asyncio.get_running_loop()
        run.relay = _Relay(pushes, **relay_options)
        run.session = socket.WeberCloudSession(FakeHass(), FakeCloudClient(), APPLIANCE_ID)
        with (
            patch.object(socket, "connect", run.relay.connect),
            patch.object(socket.ssl, "create_default_context", return_value=object()),
        ):
            task = asyncio.create_task(
                run.session.async_run(
                    lambda _status: run.reports.append(loop.time()),
                    lambda _error: run.errors.append(loop.time()),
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


def _busiest_minute(sent: list[tuple[float, int]], start: float) -> int:
    times = [moment for moment, _kind in sent if moment >= start]
    return max(sum(first <= moment < first + 60 for moment in times) for first in times)


def test_healthy_hub_keeps_one_socket_and_the_normal_request_rate() -> None:
    run = _simulate(300, [1 + 10 * n for n in range(30)])
    assert run.relay.connected_at == [0]
    assert run.errors == []
    assert len(run.reports) == 30
    assert _busiest_minute(run.relay.sent, 5) <= 14


def test_silent_hub_is_asked_at_about_the_normal_rate() -> None:
    run = _simulate(600, [1])
    assert _busiest_minute(run.relay.sent, 5) <= 14
    # The bootstrap's capability reads are not repeated while it is silent.
    assert all(kind != 0x0E for moment, kind in run.relay.sent if moment > 5)


def test_occasional_reports_do_not_multiply_requests() -> None:
    run = _simulate(600, [1 + 19 * n for n in range(31)])
    assert _busiest_minute(run.relay.sent, 5) <= 16


def test_silent_socket_is_replaced_when_the_backoff_ends() -> None:
    run = _simulate(300, [1])
    assert len(run.errors) >= 5
    for error, delay in zip(run.errors, socket.RECONNECT_DELAYS, strict=False):
        assert error + delay == pytest.approx(
            next(moment for moment in run.relay.connected_at if moment > error)
        )
    # Every silent socket is closed before or as its replacement opens.
    assert len(run.relay.closed_at) >= len(run.relay.connected_at) - 1


def test_report_during_the_reconnect_delay_is_published_from_the_same_socket() -> None:
    silent = _simulate(300, [1])
    # Aim for the 30-second delay, after the short ones have been used.
    moment = silent.errors[4] + 5
    run = _simulate(moment + 12, [1, moment, moment + 10])
    assert run.reports == [1, moment, moment + 10]
    assert run.relay.connected_at == [
        opened for opened in silent.relay.connected_at if opened < moment
    ]


def test_failed_quiet_socket_still_waits_for_the_whole_delay() -> None:
    silent = _simulate(300, [1])
    lost = silent.errors[4] + 5
    run = _simulate(300, [1], losses=(lost,))
    assert lost in run.relay.closed_at
    assert run.relay.connected_at[: len(silent.relay.connected_at)] == pytest.approx(
        silent.relay.connected_at
    )


def test_unreachable_relay_is_retried_every_ten_seconds_at_most() -> None:
    run = _simulate(120, [1], losses=(5,), fail_after=1)
    assert run.relay.connected_at == [0]
    waits = [later - earlier for earlier, later in zip(run.errors, run.errors[1:], strict=False)]
    assert waits[:4] == pytest.approx([1, 2, 5, 10])
    assert waits[4:] == pytest.approx([10] * len(waits[4:]))


def test_wake_ends_the_quiet_hold_at_once() -> None:
    silent = _simulate(300, [1])
    wake_at = silent.errors[4] + 5

    async def wake(run: _Run) -> None:
        await asyncio.sleep(wake_at)
        run.session.async_wake()

    run = _simulate(wake_at + 1, [1], during=wake)
    assert run.relay.connected_at[-1] == wake_at
