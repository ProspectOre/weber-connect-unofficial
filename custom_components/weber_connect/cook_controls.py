"""Change timers and probe targets, and confirm each change from the Hub's reports.

A command is sent once, over the socket that is already receiving reports. It is
never queued, resent or sent after a reconnect. Weber can deliver a command that
the controller then ignores, so only a later cook report counts as success.
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Callable
from typing import Any, Protocol

from .capabilities import TemperatureLimits
from .const import CLOUD_READING_MAX_AGE
from .cook_commands import (
    MAX_SIMPLE_PLAN_ID,
    MAX_TARGET_DC,
    MIN_TARGET_DC,
    SIMPLE_PROGRAM_HEX,
    CookCommand,
    RemoveProbeTarget,
    ResetTimer,
    SendProbeTarget,
    StartProbeTarget,
    StartTimer,
)
from .state import ACTIVE_SESSION_STATES

# Used when the controller reports no limits: 60 to 220 °F, rounded outward so
# that both ends can be entered in either unit.
DEFAULT_LIMITS = TemperatureLimits(155, 1045)
# A finished cook keeps its slot until it is removed.
OCCUPIED_SESSION_STATES = ACTIVE_SESSION_STATES | {"COMPLETE"}
# Any other state, including one this version does not know, is treated as in use.
FREE_SESSION_STATES = frozenset({"IDLE", "PROBED"})
CONFIRM_TIMEOUT = 15.0
CONFIRM_READ_INTERVAL = 3.0
FRESH_REPORT_TIMEOUT = 10.0
# Errors name no request, and one change can draw several. Treat any that arrive
# this soon after a command as answers to it.
COMMAND_ERROR_WINDOW = 20.0
TIMER_TOLERANCE_MS = 5000

CookReport = dict[str, Any]
Match = Callable[[CookReport], bool]


class CookControlError(RuntimeError):
    """A cook control was refused, or the Hub did not confirm it."""

    def __init__(self, reason: str, **placeholders: str) -> None:
        super().__init__(reason)
        self.reason = reason
        self.placeholders = placeholders


class CookCommandLink(Protocol):
    """The open connection that carries cook commands."""

    @property
    def cook_commands_ready(self) -> bool: ...

    @property
    def program_reads_suspended(self) -> bool: ...

    async def async_send_cook_command(self, command: CookCommand) -> None: ...

    async def async_request_cook_report(self) -> None: ...


def _row(rows: list[dict[str, Any]], slot: int) -> dict[str, Any]:
    return next((row for row in rows if row.get("slot_index") == slot), {})


def _timer_state(report: CookReport, slot: int) -> str | None:
    # A report may list only the timers in use. One it leaves out is idle.
    state: str | None = _row(report["timers"], slot).get("state", "IDLE")
    return state


def _is_simple_target(probe: dict[str, Any]) -> bool:
    program_id = probe.get("program_id_hex")
    return (
        isinstance(program_id, str)
        and program_id.replace(":", "") == SIMPLE_PROGRAM_HEX
        and type(probe.get("plan_id")) is int
    )


class CookControls:
    """Run one cook control at a time for one controller."""

    def __init__(
        self,
        link: CookCommandLink,
        *,
        confirm_timeout: float = CONFIRM_TIMEOUT,
        read_interval: float = CONFIRM_READ_INTERVAL,
    ) -> None:
        self._link = link
        self._confirm_timeout = confirm_timeout
        self._read_interval = read_interval
        self._lock = asyncio.Lock()
        self._report: CookReport | None = None
        self._report_at = 0.0
        self._waiting: tuple[Match, asyncio.Future[bool]] | None = None
        self._next_report: asyncio.Future[CookReport | None] | None = None
        self._errors_expected_until = 0.0
        self.reported_limits: tuple[TemperatureLimits, ...] = ()
        self.confirmed_changes = 0
        self.unconfirmed_changes = 0

    # Called by the connection that receives the Hub's messages.

    def receive_report(self, report: CookReport) -> None:
        """Keep the newest cook report and check it against a waiting change."""

        self._report = report
        self._report_at = asyncio.get_running_loop().time()
        self._deliver(report)
        if self._waiting is not None and self._waiting[0](report):
            self._finish(True)

    def receive_error(self) -> bool:
        """End a waiting change. Return False if the error answers a read.

        The controller's errors name no request, so this can only say that the
        change was not confirmed.
        """

        if asyncio.get_running_loop().time() >= self._errors_expected_until:
            return False
        self._finish(False)
        return True

    def connection_closed(self) -> None:
        """Forget what the closed connection reported and end a waiting change."""

        self._report = None
        self._errors_expected_until = 0.0
        self._deliver(None)
        self._finish(False)

    def _deliver(self, report: CookReport | None) -> None:
        if self._next_report is not None and not self._next_report.done():
            self._next_report.set_result(report)

    def _finish(self, confirmed: bool) -> None:
        if self._waiting is not None and not self._waiting[1].done():
            self._waiting[1].set_result(confirmed)

    # Called by entities.

    def limits(self, slot: int) -> TemperatureLimits:
        """Return the target range for a probe, bounded by a fixed ceiling."""

        limits = next(
            (item for item in self.reported_limits if item.identifier == slot),
            self.reported_limits[0] if self.reported_limits else DEFAULT_LIMITS,
        )
        low = max(limits.minimum_dc, MIN_TARGET_DC)
        high = min(limits.maximum_dc, MAX_TARGET_DC)
        return TemperatureLimits(low, high) if low < high else DEFAULT_LIMITS

    async def async_set_probe_target(self, slot: int, celsius: float) -> None:
        """Replace a probe's simple target with one temperature."""

        async with self._lock:
            probe = _row((await self._async_current_report())["probes"], slot)
            number = str(slot + 1)
            limits = self.limits(slot)
            target_dc = round(celsius * 10) if math.isfinite(celsius) else MAX_TARGET_DC + 1
            if not limits.minimum_dc <= target_dc <= limits.maximum_dc:
                raise CookControlError(
                    "target_out_of_range",
                    minimum=f"{limits.minimum_dc / 10:g}",
                    maximum=f"{limits.maximum_dc / 10:g}",
                )
            if probe.get("probe_temp_c") is None:
                raise CookControlError("probe_missing", number=number)
            if self._link.program_reads_suspended:
                raise CookControlError("target_unreadable")
            replacing = await self._async_remove_target(probe, slot)
            previous = probe.get("plan_id")
            plan_id = (previous if type(previous) is int else 0) % MAX_SIMPLE_PLAN_ID + 1

            def target_is_set(report: CookReport) -> bool:
                current = _row(report["probes"], slot)
                target = current.get("target_temperature_c")
                return (
                    current.get("state") in ACTIVE_SESSION_STATES
                    and _is_simple_target(current)
                    and current["plan_id"] == plan_id
                    and target is not None
                    and round(target * 10) == target_dc
                )

            await self._async_change(
                target_is_set,
                SendProbeTarget(slot, plan_id, target_dc),
                StartProbeTarget(slot, plan_id),
                failure="target_not_replaced" if replacing else "not_confirmed",
            )

    async def async_clear_probe_target(self, slot: int) -> None:
        """Remove a probe's simple target, if it has one."""

        async with self._lock:
            await self._async_remove_target(
                _row((await self._async_current_report())["probes"], slot), slot
            )

    async def async_start_timer(self, slot: int, minutes: int) -> None:
        """Start a timer that is idle or finished."""

        async with self._lock:
            state = _timer_state(await self._async_current_report(), slot)
            if state in ACTIVE_SESSION_STATES:
                raise CookControlError("timer_running", number=str(slot + 1))
            if state != "COMPLETE" and state not in FREE_SESSION_STATES:
                raise CookControlError("timer_state_unknown", number=str(slot + 1))
            duration_ms = minutes * 60_000

            def timer_is_running(report: CookReport) -> bool:
                timer = _row(report["timers"], slot)
                # The wire values are milliseconds, whatever the row keys say.
                remaining, elapsed = timer.get("time_remaining_s"), timer.get("time_elapsed_s")
                return (
                    timer.get("state") in ACTIVE_SESSION_STATES
                    and remaining is not None
                    and elapsed is not None
                    and abs(remaining + elapsed - duration_ms) <= TIMER_TOLERANCE_MS
                )

            await self._async_change(timer_is_running, StartTimer(slot, minutes))

    async def async_cancel_timer(self, slot: int) -> None:
        """Cancel a timer unless the Hub shows that it is idle."""

        def is_free(report: CookReport) -> bool:
            return _timer_state(report, slot) in FREE_SESSION_STATES

        async with self._lock:
            if not is_free(await self._async_current_report()):
                await self._async_change(is_free, ResetTimer(slot))

    async def _async_current_report(self) -> CookReport:
        """Ask the Hub for its state now, so a change is never based on an old one."""

        age = asyncio.get_running_loop().time() - self._report_at
        if (
            self._report is None
            or age >= CLOUD_READING_MAX_AGE
            or not self._link.cook_commands_ready
        ):
            raise CookControlError("not_connected")
        self._next_report = asyncio.get_running_loop().create_future()
        try:
            async with asyncio.timeout(FRESH_REPORT_TIMEOUT):
                await self._link.async_request_cook_report()
                report = await self._next_report
        except Exception as exc:
            raise CookControlError("not_connected") from exc
        finally:
            self._next_report = None
        if report is None:
            raise CookControlError("not_connected")
        return report

    async def _async_remove_target(self, probe: dict[str, Any], slot: int) -> bool:
        """Remove a simple target. Return False if the slot was already free."""

        if probe.get("state") in FREE_SESSION_STATES:
            return False
        if probe.get("state") not in OCCUPIED_SESSION_STATES:
            raise CookControlError("probe_state_unknown", number=str(slot + 1))
        if not _is_simple_target(probe):
            raise CookControlError("guided_cook", number=str(slot + 1))
        await self._async_change(
            lambda report: _row(report["probes"], slot).get("state") in FREE_SESSION_STATES,
            RemoveProbeTarget(slot, probe["plan_id"]),
        )
        return True

    async def _async_change(
        self, matches: Match, *commands: CookCommand, failure: str = "not_confirmed"
    ) -> None:
        """Send the commands once, then read reports until one shows the change."""

        loop = asyncio.get_running_loop()
        finished: asyncio.Future[bool] = loop.create_future()
        self._waiting = (matches, finished)
        confirmed = False
        try:
            async with asyncio.timeout(self._confirm_timeout):
                for command in commands:
                    if finished.done():
                        break
                    self._errors_expected_until = loop.time() + COMMAND_ERROR_WINDOW
                    await self._link.async_send_cook_command(command)
                while not finished.done():
                    await self._link.async_request_cook_report()
                    await asyncio.wait({finished}, timeout=self._read_interval)
            confirmed = finished.result()
        except Exception as exc:
            raise CookControlError(failure) from exc
        finally:
            self._waiting = None
            self.confirmed_changes += confirmed
            self.unconfirmed_changes += not confirmed
        if not confirmed:
            raise CookControlError(failure)
