"""Change timers, targets and settings, and confirm each change from the device's reports.

A command is sent once, over the socket that is already receiving reports. It is
never queued, resent or sent after a reconnect. Weber can deliver a command that
the controller then ignores, so only a later report counts as success.
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import AsyncIterator, Callable, Set
from contextlib import AbstractAsyncContextManager, asynccontextmanager, nullcontext, suppress
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Literal, Protocol

from .capabilities import ReportedControls, TemperatureLimits
from .const import CLOUD_READING_MAX_AGE
from .cook_commands import (
    MAX_GRILL_DC,
    MAX_SIMPLE_PLAN_ID,
    MAX_TARGET_DC,
    MIN_GRILL_DC,
    MIN_TARGET_DC,
    SIMPLE_PROGRAM_HEX,
    BurnerSetting,
    CookCommand,
    RemoveProbeTarget,
    ResetTimer,
    SendProbeTarget,
    SetBurners,
    SetDisplayContent,
    SetDisplayName,
    SetGrillTemperature,
    SetTemperatureUnit,
    ShutDown,
    StartProbeTarget,
    StartTimer,
    ToggleLight,
    burner_intensity,
    display_name_error,
)
from .options import ControlAccess, WeberOptions
from .report_clock import clock_is_newer
from .saber_frames import DISPLAY_CONTENT, TEMPERATURE_UNITS, probe_progress_only
from .state import ACTIVE_COOK_MODES, ACTIVE_SESSION_STATES, STOPPED_DEVICE_STATES

# Used when the controller reports no limits: 60 to 220 °F, rounded outward so
# that both ends can be entered in either unit.
DEFAULT_LIMITS = TemperatureLimits(155, 1045)
# A finished cook keeps its slot until it is removed.
OCCUPIED_SESSION_STATES = ACTIVE_SESSION_STATES | {"COMPLETE"}
# Any other state, including one this version does not know, is treated as in use.
FREE_SESSION_STATES = frozenset({"IDLE", "PROBED"})
# What the device reports once a target or timer has started. A plan that was only
# stored does not count.
RUNNING_SESSION_STATES = frozenset({"ACTIVE", "ACTIVE_FIXED"})
# A real Hub has taken 18 seconds to report a change.
CONFIRM_TIMEOUT = 45.0
CONFIRM_READ_INTERVAL = 3.0
# Give each read this long to be answered before the next. A Hub that takes seconds over each
# message would lose commands if more arrived than it can hold.
ANSWER_TIMEOUT = 10.0
# A settings read can queue behind a cook read. Repeating it at ten seconds
# can put another copy in line just as the first reply arrives. Allow one
# more confirmation interval, leaving time for a retry within the same limit.
SETTINGS_ANSWER_TIMEOUT = ANSWER_TIMEOUT + CONFIRM_READ_INTERVAL
FRESH_REPORT_TIMEOUT = 20.0
# A Hub ignores a start that arrives before it has stored the plan. Wait this long for a
# report of the stored plan, then start anyway, in case a device never reports one.
PLAN_STORED_TIMEOUT = 15.0
PLAN_READ_INTERVAL = 1.0
# Errors name no request, and one change can draw several. Treat any that arrive
# this soon after a command as answers to it. Keep this longer than CONFIRM_TIMEOUT.
COMMAND_ERROR_WINDOW = 50.0
TIMER_TOLERANCE_S = 5
LIGHT_REFUSAL_WAIT = 2.0
# How long a prepared shutdown, grill temperature or burner change can be confirmed.
PREPARED_WINDOW = 60.0
CHOICE_REVIEW_TIME = 2.0
# How old a report may be when a grill temperature or burner change is sent.
HEAT_REPORT_MAX_AGE = 2.0
# Main and sear burners that report whether they sense a flame.
MAIN_BURNER_TYPES = frozenset({9, 10, 11, 12})
BROILER_TYPES = frozenset({13, 14})


CookReport = dict[str, Any]
Match = Callable[[CookReport], bool]
SlotGroup = Literal["probes", "timers"]


class Source(Enum):
    """The report that shows whether a change worked."""

    COOK = "cook"
    SETTINGS = "settings"


@dataclass(slots=True)
class _PendingRead:
    """A report can arrive with a push before the waiting task resumes."""

    source: Source
    accepts: Match
    comparison: _CookComparison | None
    ready: asyncio.Future[None]
    report: CookReport | None = None

    def deliver(self, report: CookReport | None) -> None:
        if not self.ready.done():
            self.report = report
            self.ready.set_result(None)


class CookControlError(RuntimeError):
    """A cook control was refused, or the Hub did not confirm it."""

    def __init__(self, reason: str, **placeholders: str) -> None:
        super().__init__(reason)
        self.reason = reason
        self.placeholders = placeholders


class CommandNotSentError(RuntimeError):
    """The connection refused a command before writing any of it."""

    def __init__(self, message: str = "", reason: str | None = None) -> None:
        super().__init__(message)
        self.reason = reason


class CookCommandLink(Protocol):
    """The open connection that carries cook commands."""

    @property
    def cook_commands_ready(self) -> bool: ...

    def target_unreadable(self, slot: int) -> bool: ...

    def extra_status_reads(self) -> AbstractAsyncContextManager[None]: ...

    async def async_reserve_command(self) -> None: ...

    async def async_takes_requests(self) -> bool: ...

    async def async_send_cook_command(self, command: CookCommand) -> None: ...

    async def async_request_cook_report(self) -> None: ...

    async def async_request_settings_report(self) -> None: ...


DISPLAY_OPTIONS = {
    "temperature_unit": TEMPERATURE_UNITS.values(),
    "display_content": DISPLAY_CONTENT.values(),
}


def _setting_readable(report: CookReport, key: str) -> bool:
    value = report.get(key)
    return value in DISPLAY_OPTIONS[key] if key in DISPLAY_OPTIONS else value is not None


def _out_of_range(limits: TemperatureLimits) -> CookControlError:
    low, high = limits.minimum_dc / 10, limits.maximum_dc / 10
    return CookControlError(
        "target_out_of_range",
        minimum=f"{low:g}",
        maximum=f"{high:g}",
        minimum_f=f"{math.ceil(low * 1.8 + 32)}",
        maximum_f=f"{math.floor(high * 1.8 + 32)}",
    )


def _row(rows: list[dict[str, Any]], slot: int) -> dict[str, Any]:
    return next((row for row in rows if row.get("slot_index") == slot), {})


def _probe_temperature_error(probe: dict[str, Any], target_dc: int) -> str | None:
    temperature = probe.get("probe_temp_c")
    if temperature is None:
        return "probe_missing"
    if target_dc <= round(temperature * 10):
        return "target_already_reached"
    return None


@dataclass(slots=True)
class _CookComparison:
    """Follow ordered cook reports while waiting to change a slot or the lights."""

    selection: tuple[SlotGroup, int] | Literal["light"]
    target_dc: int | None = None
    timer_totals: set[int] = field(default_factory=set)
    saw_advance: bool = False
    report_with_targets: CookReport | None = None

    def agrees(self, previous: CookReport, current: CookReport, *, advanced: bool) -> bool:
        # Compare both reports with the same program information. The
        # copy never replaces the report used to authorize the command.
        if self.report_with_targets is not None:
            previous, self.report_with_targets = self.report_with_targets, None
        # An identical copy can preserve evidence from this read. It cannot
        # establish freshness or explain any change on a frozen clock.
        if not advanced:
            return self.saw_advance and current == previous
        if previous["boot_count"] != current["boot_count"]:
            return False
        if self.selection == "light":
            # Cook reports have no light state. The current capabilities
            # and access still have to permit the toggle after this wait.
            return True
        group, number = self.selection
        before = _row(previous[group], number)
        after = _row(current[group], number)
        if before == after:
            return True
        if group == "probes":
            state = before.get("state")
            if state not in FREE_SESSION_STATES and not (
                state in OCCUPIED_SESSION_STATES and _is_simple_target(before)
            ):
                return False
            running = (
                state in RUNNING_SESSION_STATES
                and before.get("session_id") is not None
                and before.get("step_id") is not None
            )
            # A crossing or disconnection vetoes the whole read, even
            # if a later report restores the old value. A consistent
            # refusal goes through normal validation for its exact reason.
            if self.target_dc is not None and _probe_temperature_error(
                before, self.target_dc
            ) != _probe_temperature_error(after, self.target_dc):
                return False
            return probe_progress_only(before, after, running=running)

        if before.get("state") not in RUNNING_SESSION_STATES:
            return False
        # During cancellation the same timer may count down. Its two counters
        # are truncated to seconds, so the totals can differ by one second
        # across the entire read. A fresh allowance per pair would allow drift.
        left, spent = before.get("time_remaining_s"), before.get("time_elapsed_s")
        remaining, elapsed = after.get("time_remaining_s"), after.get("time_elapsed_s")
        if left is None or spent is None or remaining is None or elapsed is None:
            return False
        self.timer_totals.update((left + spent, remaining + elapsed))
        return (
            remaining <= left
            and spent <= elapsed
            and max(self.timer_totals) - min(self.timer_totals) <= 1
            and before | {"time_remaining_s": remaining, "time_elapsed_s": elapsed} == after
        )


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


def _matches_plan(probe: dict[str, Any], plan_id: int, states: Set[str]) -> bool:
    return probe.get("state") in states and _is_simple_target(probe) and probe["plan_id"] == plan_id


def _is_newer(report: CookReport, last: CookReport | None) -> bool:
    """Whether the device's own clock shows that it made this report after the last one."""

    return last is not None and clock_is_newer(
        report["boot_count"],
        report["time_since_boot_raw"],
        last["boot_count"],
        last["time_since_boot_raw"],
    )


def _is_lit(burner: dict[str, Any]) -> bool:
    return burner["state"] == "on" and burner["flame_sensed"] is True


def _is_off(burner: dict[str, Any]) -> bool:
    return burner["state"] == "off" and burner["flame_sensed"] is False


def main_burners(
    report: CookReport,
    inventory: tuple[tuple[int, int], ...],
    without_levels: frozenset[int] = frozenset(),
) -> list[dict[str, Any]] | None:
    """Return every main burner, or None unless the report is clear about all of them.

    The levels of all main burners are sent together, so one unclear burner
    means that none can be changed. A burner without levels must be off, because
    the level to repeat for it while it is lit is unknown.
    """

    rows = report.get("burners", [])
    observed = sorted(
        (row["index"], row["type_value"])
        for row in rows
        if type(row["index"]) is int and type(row["type_value"]) is int
    )
    if not inventory or observed != list(inventory) or len(rows) != len(inventory):
        return None
    rows = sorted(rows, key=lambda row: row["index"])
    burners = [row for row in rows if row["type_value"] in MAIN_BURNER_TYPES]
    broilers = [row for row in rows if row["type_value"] in BROILER_TYPES]
    clear = (
        bool(burners)
        and len(burners) + len(broilers) == len(rows)
        and [row["index"] for row in burners] == list(range(len(burners)))
        and all(_is_off(row) for row in broilers)
        and all(_is_off(row) for row in burners if row["index"] in without_levels)
        and all(
            type(row["locked"]) is bool
            and (_is_off(row) or (_is_lit(row) and type(row["target_intensity_raw"]) is int))
            for row in burners
        )
    )
    return burners if clear else None


def _burner_levels(burners: list[dict[str, Any]]) -> list[tuple[bool, int | None]]:
    """Return whether each burner is lit, and the level it was asked for."""

    return [(_is_lit(row), row["target_intensity"] if _is_lit(row) else 0) for row in burners]


def _burner_settings(burners: list[dict[str, Any]]) -> tuple[BurnerSetting, ...]:
    """Repeat what every burner is already doing."""

    return tuple(
        BurnerSetting(
            row["index"],
            _is_lit(row),
            row["target_intensity_raw"] if _is_lit(row) else 0,
            row["locked"],
        )
        for row in burners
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
        self._confirm_by = math.inf
        self._read_interval = read_interval
        self._lock = asyncio.Lock()
        self._report: CookReport | None = None
        self._settings: CookReport = {}
        self._report_at = 0.0
        self._report_valid = False
        self._clock_advanced = False
        self._active_at: float | None = None
        self._session = 0
        self._stops = 0
        self._approved: tuple[CookCommand, CookReport | None, int] | None = None
        self._sent_at = 0.0
        self._sent_after: CookReport | None = None
        # The latest report since the command that did not show the change yet.
        self._unmatched: CookReport | None = None
        self.options_provider: Callable[[], WeberOptions] | None = None
        self._starting_plan: StartProbeTarget | None = None
        self._waiting: tuple[Source, Match, asyncio.Future[bool]] | None = None
        self._report_shows_change = True
        self._answered = asyncio.Event()
        self._next_report: _PendingRead | None = None
        self._errors_expected_until = 0.0
        self.reported_limits: tuple[TemperatureLimits, ...] = ()
        self.reported = ReportedControls()
        # The coordinator raises this to what the user chose for this device.
        self.access = ControlAccess.READ_ONLY
        self.burner_override = False
        # What each confirm button would send, and until when.
        self._prepared: dict[type[CookCommand], tuple[Any, float]] = {}
        self._review_until: dict[type[CookCommand], float] = {}
        self.confirmed_changes = 0
        self.unconfirmed_changes = 0
        self.unsent_changes = 0
        self.last_replacement_check_error: str | None = None

    @property
    def changing(self) -> bool:
        """Whether a change is running, so that other reads can wait for it."""

        return self._lock.locked()

    @asynccontextmanager
    async def _change_slot(self, *, shutdown: bool = False) -> AsyncIterator[None]:
        """Acquire without queuing. A busy refusal must not consume a choice."""

        if self.changing:
            raise CookControlError("shutdown_busy" if shutdown else "change_busy")
        async with self._lock:
            self._confirm_by = math.inf
            yield

    # Called by the connection that receives the Hub's messages.

    def receive_report(
        self, report: CookReport, *, received_at: float | None = None, readings_only: bool = False
    ) -> None:
        """Keep the receipt time and clock evidence of this specific report."""

        previous = self._report
        valid = not readings_only and report.get("control_evidence_valid", True)
        self._clock_advanced = valid and _is_newer(report, previous)
        # Follow only adjacent, ordered reports. A conflict breaks the chain
        # even if the next report returns to the original state.
        read = self._next_report
        if read is not None and read.comparison is not None and valid:
            read.comparison.saw_advance |= self._clock_advanced
            if (
                self._report_valid
                and previous is not None
                and read.report is previous
                and read.comparison.agrees(previous, report, advanced=self._clock_advanced)
            ):
                read.report = report
        self._report_valid = valid
        self._report = report
        self._report_at = asyncio.get_running_loop().time() if received_at is None else received_at
        if report.get("cook_mode_value") == 0:
            self._stop_grill()
        self._receive(Source.COOK, report)

    def invalidate_report(self) -> None:
        """A late frame cannot replace a reading or authorize an outstanding write."""

        self._report_valid = False
        self._clock_advanced = False

    def _stop_grill(self) -> None:
        self._stops += 1
        self._prepared.pop(SetGrillTemperature, None)
        self._prepared.pop(SetBurners, None)
        self._review_until.clear()

    def receive_settings(self, settings: CookReport) -> None:
        """Keep the last explicit state across unrelated partial settings."""

        if settings.get("device_state") == "active":
            self._active_at = asyncio.get_running_loop().time()
        elif settings.get("device_state") is not None:
            self._active_at = None
            self._stop_grill()
        # A partial report leaves out settings it says nothing about.
        self._settings |= {key: value for key, value in settings.items() if value is not None}
        self._receive(Source.SETTINGS, settings)

    def _receive(self, source: Source, report: CookReport) -> None:
        read = self._next_report
        if read is not None and source is read.source and read.accepts(report):
            read.deliver(report)
        if self._waiting is not None:
            wanted, matches, _finished = self._waiting
            if source is wanted:
                self._answered.set()
                if source is Source.COOK and (
                    not self._report_valid
                    or self._sent_after is None
                    or (
                        self._sent_after["boot_count"] is not None
                        and self._sent_after["time_since_boot_raw"]
                        and not _is_newer(report, self._sent_after)
                    )
                ):
                    return
                if matches(report):
                    self._finish(True)
                elif source is Source.COOK:
                    self._unmatched = report

    def receive_targets(self, refresh: Callable[[list[dict[str, Any]]], None]) -> None:
        """Use a matched program to compare pending reports or confirm a change.

        A real Hub can take nine seconds to send the next report.
        """

        read = self._next_report
        if (
            read is not None
            and read.comparison is not None
            and read.report is not None
            and read.report is self._report
        ):
            # A background lookup can complete between two cook reports.
            # Fill only missing targets. A change to a known value must
            # still break agreement, even if a plan ID was reused.
            probes = [dict(probe) for probe in read.report["probes"]]
            fields = (
                "target_temperature_c",
                "target_lower_temperature_c",
                "target_upper_temperature_c",
            )
            refresh([probe for probe in probes if all(probe.get(k) is None for k in fields)])
            read.comparison.report_with_targets = {**read.report, "probes": probes}
            return
        report = self._unmatched
        if self._waiting is None or report is None or report is not self._report:
            return
        probes = [dict(probe) for probe in report["probes"]]
        refresh(probes)
        if self._report_valid and self._waiting[1]({**report, "probes": probes}):
            self._finish(True)

    def receive_error(self, *, may_answer_read: bool = False) -> bool:
        """End a waiting change. Return False if the error answers a read.

        The controller's errors name no request, so this can only say that the
        change was not confirmed. If the error may answer an earlier read, a change
        that a report will show goes on waiting for that report.
        """

        if asyncio.get_running_loop().time() >= self._errors_expected_until:
            return False
        if may_answer_read and self._report_shows_change:
            return False
        self._finish(False)
        return True

    def connection_closed(self) -> None:
        """Forget what the closed connection reported and end a waiting change."""

        self._session += 1
        self._settings = {}
        self._report = None
        self._sent_after = None
        self.invalidate_report()
        self._active_at = None
        self._approved = None
        self._prepared.clear()
        self._review_until.clear()
        self.reported = ReportedControls()
        self._errors_expected_until = 0.0
        if self._next_report is not None:
            self._next_report.deliver(None)
        self._finish(False)

    def _finish(self, confirmed: bool) -> None:
        if self._waiting is not None and not self._waiting[2].done():
            self._waiting[2].set_result(confirmed)
            self._answered.set()

    def revoke(self) -> None:
        """End the grant synchronously, even if unloading later fails."""

        self.access = ControlAccess.READ_ONLY
        self.burner_override = False
        self.connection_closed()

    def _restrict_access(self) -> None:
        """Only a new setup can raise the grant, but a saved reduction applies now."""

        if self.options_provider is not None:
            saved = self.options_provider()
            if (
                self.access is ControlAccess.GRILL
                or saved.control_access is ControlAccess.READ_ONLY
            ):
                self.access = saved.control_access
            self.burner_override = self.burner_override and saved.burner_override

    def authorize_send(self, command: CookCommand) -> None:
        """Check the exact decision again immediately before the socket write."""

        approved, self._approved = self._approved, None
        if approved is None or approved[0] is not command:
            raise CommandNotSentError("This change is not allowed.")
        _, report, stops = approved
        if (
            isinstance(command, SetTemperatureUnit)
            and not _setting_readable(self._settings, "temperature_unit")
        ) or (
            isinstance(command, SetDisplayContent)
            and not _setting_readable(self._settings, "display_content")
        ):
            raise CommandNotSentError("The display setting is unreadable.", "setting_unreadable")
        if isinstance(command, (SetGrillTemperature, SetBurners, ShutDown)):
            if report is not self._report or stops != self._stops or not self._report_valid:
                raise CommandNotSentError("The grill state changed.", "grill_state_changed")
            if not self._report_is_recent() or (
                not isinstance(command, ShutDown) and not self._state_is_recent()
            ):
                raise CommandNotSentError("The grill state is stale.", "grill_state_stale")
        if report is not self._report or not self.permits(command):
            raise CommandNotSentError("This change is not allowed for this device.")
        self._sent_at = asyncio.get_running_loop().time()
        # Storing a plan cannot confirm that the target started.
        self._sent_after = None if isinstance(command, SendProbeTarget) else self._report
        self._unmatched = None

    def permits(self, command: CookCommand) -> bool:
        """Whether the user's choice and the device's own reports allow a command."""

        self._restrict_access()
        if self.access is ControlAccess.READ_ONLY or not self._report_valid:
            return False
        grill_controls = self.access is ControlAccess.GRILL
        report = self._report or {}
        match command:
            case SendProbeTarget() | StartProbeTarget() | RemoveProbeTarget():
                return self._probe_command_allowed(command)
            case SetDisplayContent():
                return self.reported.display_content
            case ToggleLight():
                return grill_controls and self.reported.light
            case ShutDown():
                return (
                    grill_controls
                    and self.reported.shutdown
                    and self._report_is_recent()
                    and report.get("cook_mode") in ACTIVE_COOK_MODES
                )
            case SetGrillTemperature(target_dc):
                limits = self.grill_limits()
                return (
                    grill_controls
                    and self._clock_advanced
                    and limits is not None
                    and self._report_is_recent()
                    and self._state_is_recent()
                    and limits.minimum_dc <= target_dc <= limits.maximum_dc
                    and report.get("cook_mode") == "grill"
                    and report.get("target_cavity_temp_c") is not None
                )
            case SetBurners(burners, index, level):
                return (
                    self.burners_supported
                    and self._clock_advanced
                    and self._changes_one_lit_burner(burners, index, level)
                )
        return True

    @property
    def burners_supported(self) -> bool:
        """Whether the user turned on the override for a grill with smart valves."""

        self._restrict_access()
        return (
            self.access is ControlAccess.GRILL
            and self.burner_override
            and self.reported.smart_valves
            and bool(self.reported.burner_inventory)
        )

    def _report_is_recent(self) -> bool:
        """Whether an active device sent its cook report less than two seconds ago."""

        now = asyncio.get_running_loop().time()
        return self._active_at is not None and now - self._report_at < HEAT_REPORT_MAX_AGE

    def _state_is_recent(self) -> bool:
        """Heat needs a new device state too. A slow answer must not block a shutdown."""

        now = asyncio.get_running_loop().time()
        return self._active_at is not None and now - self._active_at < HEAT_REPORT_MAX_AGE

    def burners_for_report(self, report: CookReport) -> list[dict[str, Any]] | None:
        """Require the complete inventory reported by the controller."""
        return main_burners(
            report, self.reported.burner_inventory, self.reported.burners_without_levels
        )

    @property
    def current_burners(self) -> list[dict[str, Any]] | None:
        """Return the current complete burner inventory when its state is clear."""
        return self.burners_for_report(self._report or {}) if self._report_valid else None

    def _changes_one_lit_burner(
        self, wanted: tuple[BurnerSetting, ...], expected_index: int, level: int
    ) -> bool:
        """Whether a new report shows that this opens no burner and leaves one lit."""

        report = self._report
        if (
            report is None
            or not self._report_is_recent()
            or not self._state_is_recent()
            or report["cook_mode"] != "manual"
        ):
            return False
        burners = self.burners_for_report(report)
        if burners is None or len(burners) != len(wanted):
            return False
        changed = [
            (now, new)
            for now, new in zip(_burner_settings(burners), wanted, strict=True)
            if now != new
        ]
        if len(changed) != 1 or not any(new.is_on for new in wanted):
            return False
        now, new = changed[0]
        return (
            now.index == expected_index
            and new.is_on == (level > 0)
            and new.intensity == (burner_intensity(level) if level else 0)
            and now.is_on
            and not now.locked
            and (now.index, now.locked) == (new.index, new.locked)
        )

    # Called by entities.

    def grill_limits(self) -> TemperatureLimits | None:
        """Return the range every reported limit agrees on, or None without one."""

        reported = self.reported.grill_limits
        if not reported:
            return None
        low = max(MIN_GRILL_DC, *(limits.minimum_dc for limits in reported))
        high = min(MAX_GRILL_DC, *(limits.maximum_dc for limits in reported))
        return TemperatureLimits(low, high) if low < high else None

    def limits(self, slot: int) -> TemperatureLimits | None:
        """Return the target range for a probe, bounded by a fixed ceiling."""

        applicable = [item for item in self.reported_limits if item.identifier in (None, slot)]
        if not applicable:
            # Another probe's unusable record says nothing about this one.
            usable = [item for item in self.reported_limits if item.minimum_dc < item.maximum_dc]
            applicable = [*usable, DEFAULT_LIMITS][:1]
        low = max(MIN_TARGET_DC, *(item.minimum_dc for item in applicable))
        high = min(MAX_TARGET_DC, *(item.maximum_dc for item in applicable))
        return TemperatureLimits(low, high) if low < high else None

    def _probe_command_allowed(
        self, command: SendProbeTarget | StartProbeTarget | RemoveProbeTarget
    ) -> bool:
        """Check the latest report before writing each probe command."""
        if self._report is None:
            return False
        probe = _row(self._report["probes"], command.slot)
        if isinstance(command, RemoveProbeTarget):
            return (
                probe.get("state") in OCCUPIED_SESSION_STATES
                and _is_simple_target(probe)
                and probe.get("plan_id") == command.plan_id
            )
        limits = self.limits(command.slot)
        temperature = probe.get("probe_temp_c")
        return (
            (
                probe.get("state") in FREE_SESSION_STATES
                or (
                    isinstance(command, StartProbeTarget)
                    and self._report_shows_plan(command, {"READY", "PRIMED"})
                )
            )
            and limits is not None
            and limits.minimum_dc <= command.target_dc <= limits.maximum_dc
            and temperature is not None
            and command.target_dc > round(temperature * 10)
            and not self._link.target_unreadable(command.slot)
        )

    @property
    def starting_plan(self) -> StartProbeTarget | None:
        """The start awaiting confirmation, even if a late report invalidated its evidence."""
        return self._starting_plan

    @property
    def confirming_probe(self) -> int | None:
        """Read only the running plan that can confirm this start.

        An older plan in the same slot can consume the only open program read.
        A refusal of that premature read would end the replacement.
        """
        start = self._starting_plan
        if (
            start is not None
            and self._unmatched is self._report
            and self._report_shows_plan(start, RUNNING_SESSION_STATES)
        ):
            return start.slot
        return None

    def _report_shows_plan(self, command: StartProbeTarget, states: Set[str]) -> bool:
        if self._report is None or not self._report_valid:
            return False
        probe = _row(self._report["probes"], command.slot)
        return _matches_plan(probe, command.plan_id, states)

    async def _async_wait_for_plan(
        self, command: StartProbeTarget, finished: asyncio.Future[bool]
    ) -> None:
        """Read reports until one shows the stored plan, for a limited time.

        No device has been seen to report a stored plan as primed, so that state does not
        end the wait early, but it does not stop the start afterwards.
        """

        loop = asyncio.get_running_loop()
        next_read = loop.time()
        deadline = next_read + PLAN_STORED_TIMEOUT
        async with self._link.extra_status_reads():
            while not finished.done() and not self._report_shows_plan(command, {"READY"}):
                now = loop.time()
                if now >= deadline:
                    return
                self._answered.clear()
                if now >= next_read:
                    await self._async_request(Source.COOK)
                    next_read = deadline
                # Wait for the first report before scheduling another read. A push
                # during the pause can show the plan is ready without another poll.
                with suppress(TimeoutError):
                    async with asyncio.timeout_at(next_read):
                        await self._answered.wait()
                    next_read = min(next_read, loop.time() + PLAN_READ_INTERVAL)

    def _validate_probe_target(self, probe: dict[str, Any], slot: int, target_dc: int) -> None:
        """Validate the reported probe and its current limits before a change."""
        number = str(slot + 1)
        limits = self.limits(slot)
        if limits is None:
            raise CookControlError("probe_limits_unavailable")
        if not limits.minimum_dc <= target_dc <= limits.maximum_dc:
            raise _out_of_range(limits)
        if reason := _probe_temperature_error(probe, target_dc):
            raise CookControlError(reason, number=number)
        if self._link.target_unreadable(slot):
            raise CookControlError("target_unreadable")

    async def _async_slot_report(
        self, group: SlotGroup, slot: int, *, must_answer: bool = True, target_dc: int | None = None
    ) -> CookReport:
        """Read one probe or timer while other slots continue reporting."""

        return await self._async_current_report(
            must_answer=must_answer, comparison=_CookComparison((group, slot), target_dc)
        )

    async def async_set_probe_target(self, slot: int, celsius: float) -> None:
        """Replace a probe's simple target with one temperature."""

        async with self._change_slot():
            target_dc = round(celsius * 10) if math.isfinite(celsius) else MAX_TARGET_DC + 1
            report = await self._async_slot_report("probes", slot, target_dc=target_dc)
            probe = _row(report["probes"], slot)
            self._validate_probe_target(probe, slot, target_dc)
            replacing = await self._async_remove_target(probe, slot)
            if replacing:
                self.last_replacement_check_error = None
                try:
                    async with self._link.extra_status_reads():
                        latest = await self._async_slot_report(
                            "probes", slot, must_answer=False, target_dc=target_dc
                        )
                    current = _row(latest["probes"], slot)
                    if current.get("state") not in FREE_SESSION_STATES:
                        raise CookControlError("probe_state_unknown", number=str(slot + 1))
                    self._validate_probe_target(current, slot, target_dc)
                except CookControlError as exc:
                    # Keep the warning about the removed target. Diagnostics can
                    # distinguish a failed check from a later store or start failure.
                    self.last_replacement_check_error = exc.reason
                    raise CookControlError("target_not_replaced") from exc
            previous = probe.get("plan_id")
            plan_id = (previous if type(previous) is int else 0) % MAX_SIMPLE_PLAN_ID + 1

            def target_is_set(report: CookReport) -> bool:
                current = _row(report["probes"], slot)
                target = current.get("target_temperature_c")
                return (
                    _matches_plan(current, plan_id, RUNNING_SESSION_STATES)
                    and target is not None
                    and round(target * 10) == target_dc
                )

            await self._async_change(
                target_is_set,
                SendProbeTarget(slot, plan_id, target_dc),
                StartProbeTarget(slot, plan_id, target_dc),
                failure="target_not_replaced" if replacing else "not_confirmed",
            )

    async def async_clear_probe_target(self, slot: int) -> None:
        """Remove a probe's simple target, if it has one."""

        async with self._change_slot():
            report = await self._async_slot_report("probes", slot)
            await self._async_remove_target(_row(report["probes"], slot), slot)

    async def async_start_timer(self, slot: int, minutes: int) -> None:
        """Start a timer that is idle or finished."""

        async with self._change_slot():
            state = _timer_state(await self._async_slot_report("timers", slot), slot)
            if state in ACTIVE_SESSION_STATES:
                raise CookControlError("timer_running", number=str(slot + 1))
            if state != "COMPLETE" and state not in FREE_SESSION_STATES:
                raise CookControlError("timer_state_unknown", number=str(slot + 1))

            def timer_is_running(report: CookReport) -> bool:
                timer = _row(report["timers"], slot)
                remaining, elapsed = timer.get("time_remaining_s"), timer.get("time_elapsed_s")
                return (
                    timer.get("state") in RUNNING_SESSION_STATES
                    and remaining is not None
                    and elapsed is not None
                    and abs(remaining + elapsed - minutes * 60) <= TIMER_TOLERANCE_S
                    and elapsed <= self._report_at - self._sent_at + TIMER_TOLERANCE_S
                )

            await self._async_change(timer_is_running, StartTimer(slot, minutes))

    async def async_cancel_timer(self, slot: int) -> None:
        """Cancel a timer that is running or finished."""

        def is_free(report: CookReport) -> bool:
            return _timer_state(report, slot) in FREE_SESSION_STATES

        async with self._change_slot():
            report = await self._async_slot_report("timers", slot)
            if is_free(report):
                return
            if _timer_state(report, slot) not in OCCUPIED_SESSION_STATES:
                raise CookControlError("timer_state_unknown", number=str(slot + 1))
            await self._async_change(is_free, ResetTimer(slot))

    async def async_set_display_name(self, name: str) -> None:
        """Rename the controller."""

        if error := display_name_error(name):
            raise CookControlError(error)
        await self._async_set("display_name", name, SetDisplayName(name))

    async def async_set_temperature_unit(self, unit: str) -> None:
        """Change the unit on the controller's own display."""

        await self._async_set("temperature_unit", unit, SetTemperatureUnit(unit == "fahrenheit"))

    async def async_set_display_content(self, content: str) -> None:
        """Change what the controller's own display shows."""

        if self.access is not ControlAccess.READ_ONLY and not self.reported.display_content:
            raise CookControlError("setting_unreadable")
        value = next(key for key, name in DISPLAY_CONTENT.items() if name == content)
        await self._async_set("display_content", content, SetDisplayContent(value))

    async def async_toggle_light(self) -> None:
        """Switch the knob lights over. No report shows whether that worked."""

        async with self._change_slot():
            await self._async_current_report(must_answer=True, comparison=_CookComparison("light"))
            if not self.permits(ToggleLight()):
                raise CookControlError("light_not_supported")
            # A status shows only that the device did not refuse, and one can arrive
            # unasked. Give a refusal time to arrive first.
            loop = asyncio.get_running_loop()
            refused_by = loop.time() + LIGHT_REFUSAL_WAIT
            await self._async_change(
                lambda _report: loop.time() >= refused_by,
                ToggleLight(),
                source=Source.SETTINGS,
                report_shows_change=False,
                answer_timeout=SETTINGS_ANSWER_TIMEOUT,
            )

    def _prepare(self, command: type[CookCommand], value: Any = None) -> None:
        """Remember one risky change for a short time. This sends nothing."""

        now = asyncio.get_running_loop().time()
        if not self._is_prepared(command):
            self._review_until.pop(command, None)
        elif self._prepared[command][0] != value:
            self._review_until[command] = now + CHOICE_REVIEW_TIME
        self._prepared[command] = (value, now + PREPARED_WINDOW)

    def _is_prepared(self, command: type[CookCommand]) -> bool:
        expires = self._prepared.get(command, (None, 0.0))[1]
        return asyncio.get_running_loop().time() < expires

    def _take_prepared(self, command: type[CookCommand]) -> tuple[Any, float]:
        """Return a prepared change, which can be used only once."""

        if asyncio.get_running_loop().time() < self._review_until.get(command, 0.0):
            raise CookControlError("choice_changed")
        return self._prepared.pop(command, (None, 0.0))

    def prepare_grill_temperature(self, celsius: float) -> None:
        """Remember a new grill temperature until it is confirmed."""

        self._prepare(SetGrillTemperature, celsius)

    def prepared_grill_temperature(self) -> float | None:
        """Return the temperature that confirming now would send."""

        if not self._is_prepared(SetGrillTemperature):
            return None
        celsius: float = self._prepared[SetGrillTemperature][0]
        return celsius

    async def async_confirm_grill_temperature(self) -> None:
        """Send the prepared temperature to a grill that is cooking in grill mode."""

        async with self._change_slot():
            celsius, expires = self._take_prepared(SetGrillTemperature)
            limits = self.grill_limits()
            if self.access is not ControlAccess.GRILL or limits is None:
                raise CookControlError("grill_temperature_not_supported")

            def target_is_set(report: CookReport) -> bool:
                target = report.get("target_cavity_temp_c")
                return (
                    report.get("cook_mode") == "grill"
                    and target is not None
                    and round(target * 10) == target_dc
                )

            if asyncio.get_running_loop().time() >= expires:
                raise CookControlError("grill_temperature_not_prepared")
            target_dc = round(celsius * 10) if math.isfinite(celsius) else MAX_GRILL_DC + 1
            if not limits.minimum_dc <= target_dc <= limits.maximum_dc:
                raise _out_of_range(limits)
            command = SetGrillTemperature(target_dc)
            report, active = await self._async_new_cook_report()
            if not active or not self.permits(command):
                raise CookControlError("grill_not_cooking")
            if not target_is_set(report):
                await self._async_change(target_is_set, command)

    def prepare_burner_level(self, index: int, level: int) -> None:
        """Remember one burner change until it is confirmed."""

        self._prepare(SetBurners, (index, level))

    def prepared_burner_level(self, index: int) -> int | None:
        """Return the level that confirming now would set for this burner."""

        if not self._is_prepared(SetBurners):
            return None
        chosen, level = self._prepared[SetBurners][0]
        return level if chosen == index else None

    async def async_confirm_burner_level(self) -> None:
        """Send the prepared burner change, if every main burner's state is clear."""

        async with self._change_slot():
            prepared, expires = self._take_prepared(SetBurners)
            if not self.burners_supported:
                raise CookControlError("burner_not_supported")
            if asyncio.get_running_loop().time() >= expires:
                raise CookControlError("burner_not_prepared")
            index, level = prepared
            report, active = await self._async_new_cook_report(unclear="burner_unclear")
            reported = self.burners_for_report(report) or []
            if not active or not 0 <= index < len(reported):
                raise CookControlError("burner_unclear")
            burners = _burner_settings(reported)
            changed = BurnerSetting(
                index, level > 0, burner_intensity(level) if level else 0, burners[index].locked
            )
            wanted = _burner_levels(reported)
            if wanted[index] == (level > 0, level):
                raise CookControlError("burner_already_set", number=str(index + 1))
            wanted[index] = (level > 0, level)
            command = SetBurners((*burners[:index], changed, *burners[index + 1 :]), index, level)
            if not self.permits(command):
                raise CookControlError("burner_unclear")

            def burners_are_set(report: CookReport) -> bool:
                # Every burner was sent, so check every flame and level. A lit burner
                # without a flame may be letting gas out.
                return _burner_levels(self.burners_for_report(report) or []) == wanted

            await self._async_change(burners_are_set, command, failure="burner_not_confirmed")

    def prepare_shutdown(self) -> None:
        """Allow one shutdown for a short time."""

        self._prepare(ShutDown)

    @property
    def shutdown_prepared(self) -> bool:
        """Return whether confirming now would shut the grill down."""

        return self._is_prepared(ShutDown)

    def discard_shutdown(self) -> None:
        """Take back a prepared shutdown."""

        self._take_prepared(ShutDown)

    async def async_shut_down(self) -> None:
        """End the cook, if this was prepared and the grill says it is cooking."""

        async with self._change_slot(shutdown=True):
            _nothing, expires = self._take_prepared(ShutDown)
            if self.access is not ControlAccess.GRILL or not self.reported.shutdown:
                raise CookControlError("shutdown_not_supported")
            if asyncio.get_running_loop().time() >= expires:
                raise CookControlError("shutdown_not_prepared")
            _report, active = await self._async_new_cook_report(shutdown=True)
            if not active or not self.permits(ShutDown()):
                raise CookControlError("shutdown_not_cooking")
            await self._async_change(
                lambda report: report["device_state"] in STOPPED_DEVICE_STATES,
                ShutDown(),
                failure="shutdown_not_confirmed",
                unsent="shutdown_not_sent",
                source=Source.SETTINGS,
            )

    async def _async_new_cook_report(
        self, *, shutdown: bool = False, unclear: str = "report_unclear"
    ) -> tuple[CookReport, bool]:
        """A stop during either read cancels the decision, even after a quick restart."""

        stops = self._stops
        offline = "shutdown_not_sent" if shutdown else "not_connected"
        await self._async_current_report(
            Source.SETTINGS,
            lambda report: report["device_state"] is not None,
            failure=offline,
            offline=offline,
        )
        last = self._report
        report = await self._async_current_report(
            accepts=lambda report: shutdown or _is_newer(report, last),
            failure=offline if shutdown else "report_age_unknown",
            unclear=unclear,
            offline=offline,
        )
        if not shutdown and self._active_at is not None and not self._state_is_recent():
            raise CookControlError("grill_state_stale")
        return report, stops == self._stops and self._active_at is not None

    async def _async_set(self, key: str, value: str, command: CookCommand) -> None:
        async with self._change_slot():
            await self._async_current_report(
                Source.SETTINGS,
                lambda report: _setting_readable(report, key),
                failure="setting_unreadable",
                must_answer=True,
                answer_timeout=SETTINGS_ANSWER_TIMEOUT,
            )
            # A newer report may have changed this setting during the
            # send reservation. Unrelated partial reports omit the key.
            if self._settings[key] != value:
                await self._async_change(
                    lambda report: report[key] == value,
                    command,
                    source=Source.SETTINGS,
                    answer_timeout=SETTINGS_ANSWER_TIMEOUT,
                )

    async def _async_request(self, source: Source) -> None:
        if source is Source.COOK:
            await self._link.async_request_cook_report()
        else:
            await self._link.async_request_settings_report()

    async def _async_current_report(
        self,
        source: Source = Source.COOK,
        accepts: Match = lambda _report: True,
        *,
        failure: str = "not_connected",
        offline: str = "not_connected",
        unclear: str = "report_unclear",
        must_answer: bool = False,
        comparison: _CookComparison | None = None,
        answer_timeout: float = ANSWER_TIMEOUT,
    ) -> CookReport:
        """Ask the Hub for its state now, so a change is never based on an old one.

        `must_answer` first refuses a device that sends reports but takes no requests.
        Grill commands leave it off: one that makes a grill safer is always worth sending.
        They also send no extra reads here, because a second report would veto the command.
        """

        self._restrict_access()
        if self.access is ControlAccess.READ_ONLY:
            raise CookControlError("controls_off")
        session = self._session
        age = asyncio.get_running_loop().time() - self._report_at
        if (
            self._report is None
            or age >= CLOUD_READING_MAX_AGE
            or not self._link.cook_commands_ready
        ):
            raise CookControlError(offline)
        async with self._link.extra_status_reads() if must_answer else nullcontext():
            if must_answer:
                await self._async_check_requests_arrive()
            received: asyncio.Future[None] = asyncio.get_running_loop().create_future()
            read = _PendingRead(source, accepts, comparison, received)
            self._next_report = read
            try:
                loop = asyncio.get_running_loop()
                read_by = loop.time() + FRESH_REPORT_TIMEOUT
                async with asyncio.timeout_at(read_by):
                    while not received.done():
                        await self._async_request(source)
                        await asyncio.wait({received}, timeout=answer_timeout)
                if read.report is not None and (comparison is not None or must_answer):
                    # Keep the original combined deadline. A reservation
                    # past the read deadline spends confirmation time.
                    # The report itself must not age out during the wait.
                    now = loop.time()
                    self._confirm_by = read_by + self._confirm_timeout
                    async with asyncio.timeout_at(
                        min(self._confirm_by, now + FRESH_REPORT_TIMEOUT)
                    ):
                        await self._link.async_reserve_command()
                report = read.report
            except Exception as exc:
                raise CookControlError(failure) from exc
            finally:
                self._next_report = None
        if report is None or session != self._session:
            raise CookControlError(offline)
        if source is Source.COOK and (
            report is not self._report or report.get("control_evidence_valid") is False
        ):
            raise CookControlError(unclear)
        if source is Source.COOK and not self._report_valid:
            raise CookControlError("report_age_unknown")
        return report

    async def _async_check_requests_arrive(self) -> None:
        try:
            arrive = await self._link.async_takes_requests()
        except Exception as exc:
            raise CookControlError("not_connected") from exc
        if not arrive:
            raise CookControlError("not_taking_requests")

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
        self,
        matches: Match,
        *commands: CookCommand,
        failure: str = "not_confirmed",
        unsent: str = "not_connected",
        source: Source = Source.COOK,
        report_shows_change: bool = True,
        answer_timeout: float = ANSWER_TIMEOUT,
    ) -> None:
        """Send the commands once, then read reports until one shows the change."""

        loop = asyncio.get_running_loop()
        finished: asyncio.Future[bool] = loop.create_future()
        self._waiting = (source, matches, finished)
        self._sent_after = None
        self._unmatched = None
        self._report_shows_change = report_shows_change
        confirmed = nothing_sent = False
        try:
            deadline = min(self._confirm_by, loop.time() + self._confirm_timeout)
            async with asyncio.timeout_at(deadline) as window:
                for number, command in enumerate(commands):
                    if isinstance(command, StartProbeTarget):
                        # The target cannot be running while we wait for its plan.
                        # Exclude only that bounded wait. Both command writes still count.
                        waiting_since = loop.time()
                        await self._async_wait_for_plan(command, finished)
                        await self._link.async_reserve_command()
                        waited = min(PLAN_STORED_TIMEOUT, loop.time() - waiting_since)
                        window.reschedule(deadline + waited)
                    if finished.done():
                        break
                    if isinstance(command, StartProbeTarget):
                        self._starting_plan = command
                    self._approved = (command, self._report, self._stops)
                    self._errors_expected_until = loop.time() + COMMAND_ERROR_WINDOW
                    try:
                        await self._link.async_send_cook_command(command)
                    except CommandNotSentError as exc:
                        nothing_sent = number == 0
                        unsent = exc.reason or unsent
                        raise
                async with self._link.extra_status_reads():
                    while not finished.done():
                        self._answered.clear()
                        await self._async_request(source)
                        with suppress(TimeoutError):
                            async with asyncio.timeout(answer_timeout):
                                await self._answered.wait()
                        await asyncio.wait({finished}, timeout=self._read_interval)
            confirmed = finished.result()
        except Exception as exc:
            # Losing the old target matters more than why the new one was not sent.
            keep = not nothing_sent or failure == "target_not_replaced"
            raise CookControlError(failure if keep else unsent) from exc
        finally:
            self._waiting = None
            self._approved = None
            self._starting_plan = None
            self.confirmed_changes += confirmed
            self.unsent_changes += nothing_sent
            self.unconfirmed_changes += not confirmed and not nothing_sent
        if not confirmed:
            raise CookControlError(failure)
