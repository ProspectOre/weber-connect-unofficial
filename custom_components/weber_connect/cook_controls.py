"""Change timers, targets and settings, and confirm each change from the device's reports.

A command is sent once, over the socket that is already receiving reports. It is
never queued, resent or sent after a reconnect. Weber can deliver a command that
the controller then ignores, so only a later report counts as success.
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Callable
from enum import Enum
from itertools import count
from typing import Any, Protocol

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
    valid_display_name,
)
from .options import ControlAccess
from .saber_frames import DISPLAY_CONTENT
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
TIMER_TOLERANCE_S = 5
# How long a prepared shutdown can be confirmed.
SHUTDOWN_WINDOW = 60.0
# The same for a burner change, and how old a report may be when one is sent.
BURNER_WINDOW = 60.0
BURNER_REPORT_MAX_AGE = 2.0
# Main and sear burners that report whether they sense a flame.
MAIN_BURNER_TYPES = frozenset({9, 10, 11, 12})
BROILER_TYPES = frozenset({13, 14})
STOPPED_DEVICE_STATES = frozenset({"idle", "shutting_down", "off"})

CookReport = dict[str, Any]
Match = Callable[[CookReport], bool]


class Source(Enum):
    """The report that shows whether a change worked."""

    COOK = "cook"
    SETTINGS = "settings"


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

    def target_unreadable(self, slot: int) -> bool: ...

    async def async_send_cook_command(self, command: CookCommand) -> None: ...

    async def async_request_cook_report(self) -> None: ...

    async def async_request_settings_report(self) -> None: ...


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


def _is_lit(burner: dict[str, Any]) -> bool:
    return burner["state"] == "on" and burner["flame_sensed"] is True


def _is_off(burner: dict[str, Any]) -> bool:
    return burner["state"] == "off" and burner["flame_sensed"] is not True


def main_burners(report: CookReport) -> list[dict[str, Any]] | None:
    """Return every main burner, or None unless the report is clear about all of them.

    The levels of all main burners are sent together, so one unclear burner
    means that none can be changed.
    """

    rows = report.get("burners", [])
    burners = [row for row in rows if row["type_value"] in MAIN_BURNER_TYPES]
    broilers = [row for row in rows if row["type_value"] in BROILER_TYPES]
    clear = (
        bool(burners)
        and len(burners) + len(broilers) == len(rows)
        and [row["index"] for row in burners] == list(range(len(burners)))
        and all(_is_off(row) for row in broilers)
        and all(
            type(row["locked"]) is bool
            and (_is_off(row) or (_is_lit(row) and type(row["target_intensity_raw"]) is int))
            for row in burners
        )
    )
    return burners if clear else None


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
        self._read_interval = read_interval
        self._lock = asyncio.Lock()
        self._report: CookReport | None = None
        self._report_at = 0.0
        self._waiting: tuple[Source, Match, asyncio.Future[bool]] | None = None
        self._next_report: tuple[Source, Match, asyncio.Future[CookReport | None]] | None = None
        self._errors_expected_until = 0.0
        self.reported_limits: tuple[TemperatureLimits, ...] = ()
        self.reported = ReportedControls()
        # The coordinator raises this to what the user chose for this device.
        self.access = ControlAccess.READ_ONLY
        self.burner_override = False
        self._burner_change: tuple[int, int, float] | None = None
        self._shutdown_ready_until = 0.0
        self.confirmed_changes = 0
        self.unconfirmed_changes = 0

    # Called by the connection that receives the Hub's messages.

    def receive_report(self, report: CookReport) -> None:
        """Keep the newest cook report and check it against a waiting change."""

        self._report = report
        self._report_at = asyncio.get_running_loop().time()
        self._receive(Source.COOK, report)

    def receive_settings(self, settings: CookReport) -> None:
        """Check the settings in one status report, which may list only some."""

        self._receive(Source.SETTINGS, settings)

    def _receive(self, source: Source, report: CookReport) -> None:
        if self._next_report is not None:
            wanted, accepts, _future = self._next_report
            if source is wanted and accepts(report):
                self._deliver(report)
        if self._waiting is not None:
            wanted, matches, _finished = self._waiting
            if source is wanted and matches(report):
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
        if self._next_report is not None and not self._next_report[2].done():
            self._next_report[2].set_result(report)

    def _finish(self, confirmed: bool) -> None:
        if self._waiting is not None and not self._waiting[2].done():
            self._waiting[2].set_result(confirmed)

    def permits(self, command: CookCommand) -> bool:
        """Whether the user's choice and the device's own reports allow a command."""

        if self.access is ControlAccess.READ_ONLY:
            return False
        grill_controls = self.access is ControlAccess.GRILL
        report = self._report or {}
        match command:
            case SetDisplayContent():
                return self.reported.display_content
            case ToggleLight():
                return grill_controls and self.reported.light
            case ShutDown():
                # Mode zero, or none at all, means that nothing is cooking.
                return (
                    grill_controls
                    and self.reported.shutdown
                    and bool(report.get("cook_mode_value"))
                )
            case SetGrillTemperature(target_dc):
                limits = self.grill_limits()
                return (
                    grill_controls
                    and limits is not None
                    and limits.minimum_dc <= target_dc <= limits.maximum_dc
                    and report.get("cook_mode") == "grill"
                    and report.get("target_cavity_temp_c") is not None
                )
            case SetBurners(burners):
                return self.burners_supported and self._changes_one_lit_burner(burners)
        return True

    @property
    def burners_supported(self) -> bool:
        """Whether the user turned on the override for a grill with smart valves."""

        return (
            self.access is ControlAccess.GRILL
            and self.burner_override
            and self.reported.smart_valves
        )

    def _changes_one_lit_burner(self, wanted: tuple[BurnerSetting, ...]) -> bool:
        """Whether a new report shows that this opens no burner and leaves one lit."""

        age = asyncio.get_running_loop().time() - self._report_at
        report = self._report
        if report is None or age > BURNER_REPORT_MAX_AGE or report["cook_mode"] != "manual":
            return False
        burners = main_burners(report)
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
        return now.is_on and not now.locked and (now.index, now.locked) == (new.index, new.locked)

    # Called by entities.

    def grill_limits(self) -> TemperatureLimits | None:
        """Return the range every reported limit agrees on, or None without one."""

        reported = self.reported.grill_limits
        if not reported:
            return None
        low = max(MIN_GRILL_DC, *(limits.minimum_dc for limits in reported))
        high = min(MAX_GRILL_DC, *(limits.maximum_dc for limits in reported))
        return TemperatureLimits(low, high) if low < high else None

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
            if self._link.target_unreadable(slot):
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

            def timer_is_running(report: CookReport) -> bool:
                timer = _row(report["timers"], slot)
                remaining, elapsed = timer.get("time_remaining_s"), timer.get("time_elapsed_s")
                return (
                    timer.get("state") in ACTIVE_SESSION_STATES
                    and remaining is not None
                    and elapsed is not None
                    and abs(remaining + elapsed - minutes * 60) <= TIMER_TOLERANCE_S
                )

            await self._async_change(timer_is_running, StartTimer(slot, minutes))

    async def async_cancel_timer(self, slot: int) -> None:
        """Cancel a timer that is running or finished."""

        def is_free(report: CookReport) -> bool:
            return _timer_state(report, slot) in FREE_SESSION_STATES

        async with self._lock:
            report = await self._async_current_report()
            if is_free(report):
                return
            if _timer_state(report, slot) not in OCCUPIED_SESSION_STATES:
                raise CookControlError("timer_state_unknown", number=str(slot + 1))
            await self._async_change(is_free, ResetTimer(slot))

    async def async_set_display_name(self, name: str) -> None:
        """Rename the controller."""

        name = name.strip()
        if not valid_display_name(name):
            raise CookControlError("name_invalid")
        await self._async_set("display_name", name, SetDisplayName(name))

    async def async_set_temperature_unit(self, unit: str) -> None:
        """Change the unit on the controller's own display."""

        await self._async_set("temperature_unit", unit, SetTemperatureUnit(unit == "fahrenheit"))

    async def async_set_display_content(self, content: str) -> None:
        """Change what the controller's own display shows."""

        value = next(key for key, name in DISPLAY_CONTENT.items() if name == content)
        await self._async_set("display_content", content, SetDisplayContent(value))

    async def async_toggle_light(self) -> None:
        """Switch the knob lights over. No report shows whether that worked."""

        async with self._lock:
            await self._async_current_report()
            if not self.permits(ToggleLight()):
                raise CookControlError("light_not_supported")
            # An answer shows only that the device did not refuse. The first one may
            # belong to a read sent before the command, so wait for the second.
            answers = count(1)
            await self._async_change(
                lambda _report: next(answers) > 1, ToggleLight(), source=Source.SETTINGS
            )

    async def async_set_grill_temperature(self, celsius: float) -> None:
        """Change the target of a grill that is already cooking in grill mode."""

        limits = self.grill_limits()
        if self.access is not ControlAccess.GRILL or limits is None:
            raise CookControlError("grill_temperature_not_supported")
        target_dc = round(celsius * 10) if math.isfinite(celsius) else MAX_GRILL_DC + 1
        if not limits.minimum_dc <= target_dc <= limits.maximum_dc:
            raise CookControlError(
                "target_out_of_range",
                minimum=f"{limits.minimum_dc / 10:g}",
                maximum=f"{limits.maximum_dc / 10:g}",
            )
        command = SetGrillTemperature(target_dc)

        def target_is_set(report: CookReport) -> bool:
            target = report.get("target_cavity_temp_c")
            return (
                report.get("cook_mode") == "grill"
                and target is not None
                and round(target * 10) == target_dc
            )

        async with self._lock:
            status = await self._async_current_report(
                Source.SETTINGS, lambda report: report["device_state"] is not None
            )
            report = await self._async_current_report()
            if status["device_state"] != "active" or not self.permits(command):
                raise CookControlError("grill_not_cooking")
            if not target_is_set(report):
                await self._async_change(target_is_set, command)

    def prepare_burner_level(self, index: int, level: int) -> None:
        """Remember one burner change for a short time. This sends nothing."""

        self._burner_change = (
            index,
            level,
            asyncio.get_running_loop().time() + BURNER_WINDOW,
        )

    def prepared_burner_level(self, index: int) -> int | None:
        """Return the level that confirming now would set for this burner."""

        change = self._burner_change
        if change is None or change[0] != index or asyncio.get_running_loop().time() >= change[2]:
            return None
        return change[1]

    async def async_confirm_burner_level(self) -> None:
        """Send the prepared burner change, if every main burner's state is clear."""

        prepared, self._burner_change = self._burner_change, None
        if not self.burners_supported:
            raise CookControlError("burner_not_supported")
        if prepared is None:
            raise CookControlError("burner_not_prepared")
        index, level, expires = prepared
        async with self._lock:
            # Another change may have held this one up.
            if asyncio.get_running_loop().time() >= expires:
                raise CookControlError("burner_not_prepared")
            status = await self._async_current_report(
                Source.SETTINGS, lambda report: report["device_state"] is not None
            )
            report = await self._async_current_report()
            burners = _burner_settings(main_burners(report) or [])
            if status["device_state"] != "active" or not 0 <= index < len(burners):
                raise CookControlError("burner_unclear")
            changed = BurnerSetting(
                index, level > 0, burner_intensity(level) if level else 0, burners[index].locked
            )
            command = SetBurners((*burners[:index], changed, *burners[index + 1 :]))
            if not self.permits(command):
                raise CookControlError("burner_unclear")

            def burner_is_set(report: CookReport) -> bool:
                # Every burner was sent, so check every flame. A lit burner without
                # one may be letting gas out.
                burners = main_burners(report) or []
                return [_is_lit(row) for row in burners] == [
                    burner.is_on for burner in command.burners
                ] and (level == 0 or burners[index]["target_intensity"] == level)

            await self._async_change(burner_is_set, command, failure="burner_not_confirmed")

    def prepare_shutdown(self) -> None:
        """Allow one shutdown for a short time."""

        self._shutdown_ready_until = asyncio.get_running_loop().time() + SHUTDOWN_WINDOW

    async def async_shut_down(self) -> None:
        """End the cook, if this was prepared and the grill says it is cooking."""

        ready_until, self._shutdown_ready_until = self._shutdown_ready_until, 0.0
        if self.access is not ControlAccess.GRILL or not self.reported.shutdown:
            raise CookControlError("shutdown_not_supported")
        async with self._lock:
            # Another change may have held this one up.
            if asyncio.get_running_loop().time() >= ready_until:
                raise CookControlError("shutdown_not_prepared")
            status = await self._async_current_report(
                Source.SETTINGS,
                lambda report: report["device_state"] is not None,
                failure="shutdown_not_sent",
            )
            await self._async_current_report(failure="shutdown_not_sent")
            if status["device_state"] != "active" or not self.permits(ShutDown()):
                raise CookControlError("shutdown_not_cooking")
            await self._async_change(
                lambda report: report["device_state"] in STOPPED_DEVICE_STATES,
                ShutDown(),
                failure="shutdown_not_confirmed",
                source=Source.SETTINGS,
            )

    async def _async_set(self, key: str, value: str, command: CookCommand) -> None:
        async with self._lock:
            settings = await self._async_current_report(
                Source.SETTINGS,
                lambda report: report[key] is not None,
                failure="setting_unreadable",
            )
            if settings[key] != value:
                await self._async_change(
                    lambda report: report[key] == value, command, source=Source.SETTINGS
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
    ) -> CookReport:
        """Ask the Hub for its state now, so a change is never based on an old one."""

        if self.access is ControlAccess.READ_ONLY:
            raise CookControlError("controls_off")
        age = asyncio.get_running_loop().time() - self._report_at
        if (
            self._report is None
            or age >= CLOUD_READING_MAX_AGE
            or not self._link.cook_commands_ready
        ):
            raise CookControlError("not_connected")
        received: asyncio.Future[CookReport | None] = asyncio.get_running_loop().create_future()
        self._next_report = (source, accepts, received)
        try:
            async with asyncio.timeout(FRESH_REPORT_TIMEOUT):
                await self._async_request(source)
                report = await received
        except Exception as exc:
            raise CookControlError(failure) from exc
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
        self,
        matches: Match,
        *commands: CookCommand,
        failure: str = "not_confirmed",
        source: Source = Source.COOK,
    ) -> None:
        """Send the commands once, then read reports until one shows the change."""

        loop = asyncio.get_running_loop()
        finished: asyncio.Future[bool] = loop.create_future()
        self._waiting = (source, matches, finished)
        confirmed = False
        try:
            async with asyncio.timeout(self._confirm_timeout):
                for command in commands:
                    if finished.done():
                        break
                    self._errors_expected_until = loop.time() + COMMAND_ERROR_WINDOW
                    await self._link.async_send_cook_command(command)
                while not finished.done():
                    await self._async_request(source)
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
