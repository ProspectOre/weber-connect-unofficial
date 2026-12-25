"""Match optional program replies to the current physical probe sessions."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .const import MAX_PROBE_SLOTS
from .programs import (
    SUPPORTED_PROGRAM_VERSIONS,
    ProbeProgram,
    ProbeTarget,
    ProgramDecodeError,
    parse_probe_program,
)
from .state import ACTIVE_SESSION_STATES

PROGRAM_REFRESH_SECONDS = 30.0
PROGRAM_MAX_AGE_SECONDS = 60.0
PROGRAM_MAX_RETRY_SECONDS = 300.0
REFUSED_RETRY_SECONDS = 300.0
REFUSED_MAX_RETRY_SECONDS = 3600.0
# The Weber app keeps showing the target of a finished cook.
TARGET_SESSION_STATES = ACTIVE_SESSION_STATES | {"COMPLETE"}


@dataclass(frozen=True, slots=True)
class _SessionKey:
    session_id: int
    program_id: str
    plan_id: int


@dataclass(slots=True)
class _Record:
    key: _SessionKey
    program: ProbeProgram | None = None
    expires_at: float = 0.0
    request_after: float = 0.0
    pending_until: float = 0.0
    # Reads in a row that brought no usable reply.
    misses: int = 0
    # An unreadable reply arrived that may have been for this read.
    in_doubt: bool = False


class ProbeTargets:
    """Keep bounded program reads separate from the required temperature stream."""

    def __init__(self) -> None:
        self._records: dict[int, _Record] = {}
        # The record object is a local session generation. Retain outstanding
        # owners even when an active session disappears or reuses its wire IDs.
        self._pending: dict[int, _Record] = {}
        self.requests_suspended = False
        self._resume_at = 0.0
        self._refusals = 0
        self._refused_once = False
        self.read_counts = dict.fromkeys(
            ("requested", "matched", "mismatched", "late", "unreadable", "unanswered", "refused"),
            0,
        )

    def clear(self) -> None:
        self._records.clear()
        self._pending.clear()

    def _release_missed(self, now: float) -> None:
        """Let a slot be read again after a lost or unreadable reply.

        Ask again when the reply window ends, as the Weber app does. Wait longer
        after each further miss, up to PROGRAM_MAX_RETRY_SECONDS.
        """
        for slot, record in list(self._pending.items()):
            if now < record.pending_until:
                continue
            del self._pending[slot]
            self.read_counts["unanswered"] += 1
            record.misses += 1
            if record.misses > 1:
                delay = PROGRAM_REFRESH_SECONDS * 2 ** min(record.misses - 2, 8)
                record.request_after = now + min(delay, PROGRAM_MAX_RETRY_SECONDS)

    def sync(
        self, probes: list[dict[str, Any]], version: int, now: float, *, idle: bool = True
    ) -> list[int]:
        """Apply only current step targets and return bounded probe slots to read.

        After a refusal, ask again only while no other read is open, so that a
        second refusal can't be mistaken for one of theirs.
        """

        self._release_missed(now)
        if self.requests_suspended and now >= self._resume_at:
            self.requests_suspended = False
        may_ask = idle or not self._refusals
        active: dict[int, _Record] = {}
        due: list[int] = []
        for probe in probes:
            probe["target_temperature_c"] = None
            probe["target_lower_temperature_c"] = None
            probe["target_upper_temperature_c"] = None
            slot = probe.get("slot_index")
            session_id = probe.get("session_id")
            program_id = probe.get("program_id_hex")
            if isinstance(program_id, str):
                program_id = program_id.replace(":", "")
            plan_id = probe.get("plan_id")
            step_id = probe.get("step_id")
            if (
                self.requests_suspended
                or version < SUPPORTED_PROGRAM_VERSIONS[0]
                or type(slot) is not int
                or not 0 <= slot < MAX_PROBE_SLOTS
                or slot in active
                or type(session_id) is not int
                or type(plan_id) is not int
                or type(step_id) is not int
                or probe.get("state") not in TARGET_SESSION_STATES
                or not isinstance(program_id, str)
                or len(program_id) != 32
                or not all(char in "0123456789abcdef" for char in program_id)
            ):
                continue
            key = _SessionKey(session_id, program_id, plan_id)
            record = self._records.get(slot)
            if record is None or record.key != key:
                record = _Record(key)
            active[slot] = record
            if record.program is not None and now < record.expires_at:
                targets = record.program.targets
                if step_id not in targets and targets and probe["state"] == "COMPLETE":
                    step_id = next(reversed(targets))
                target = targets.get(step_id)
                if target is not None:
                    self._apply(probe, target)
            if may_ask and now >= record.request_after and slot not in self._pending:
                due.append(slot)
        self._records = active
        return due

    @staticmethod
    def _apply(probe: dict[str, Any], target: ProbeTarget) -> None:
        if target.lower_c is None or target.lower_c == target.upper_c:
            probe["target_temperature_c"] = target.upper_c
        else:
            probe["target_lower_temperature_c"] = target.lower_c
            probe["target_upper_temperature_c"] = target.upper_c

    def requested(self, slot: int, now: float) -> None:
        record = self._records[slot]
        record.request_after = now + PROGRAM_REFRESH_SECONDS
        record.pending_until = record.request_after
        self._pending[slot] = record
        self.read_counts["requested"] += 1

    def unreadable(self, slot: int, now: float) -> bool:
        """Whether the last finished read of this slot's session brought no usable reply."""

        record = self._records.get(slot)
        return self.requests_suspended or (
            record is not None
            and (
                record.misses > 0
                or record.in_doubt
                or (self._pending.get(slot) is record and now >= record.pending_until)
            )
        )

    def controller_error(self, now: float) -> bool:
        """Return whether an outstanding optional read could explain the error.

        Controller sequences do not echo requests and errors carry no request
        identity, and a device that is starting up can refuse a read it later
        answers. Stop asking for a while, longer after each refusal in a row.
        """
        if any(now < record.pending_until for record in self._pending.values()):
            self.requests_suspended = True
            self._resume_at = now + min(
                REFUSED_RETRY_SECONDS * 2 ** min(self._refusals, 8), REFUSED_MAX_RETRY_SECONDS
            )
            self._refusals += 1
            self.read_counts["refused"] += 1
            self.clear()
            return True
        return False

    def command_error(self, now: float, retry_after: float) -> None:
        """Release reads that an error meant for a command might have answered.

        Read again after a pause. If that is refused too, the device does not
        return target details for now, so stop asking for a while.
        """
        outstanding = [record for record in self._pending.values() if now < record.pending_until]
        if not outstanding:
            return
        if self._refused_once:
            self.controller_error(now)
            return
        self._refused_once = True
        for record in outstanding:
            record.request_after = now + retry_after
        self._pending.clear()

    def receive(self, payload: bytes, version: int, now: float) -> None:
        """Match embedded identity during the current request's bounded window.

        The controller uses an independent inbound sequence. Neither that
        sequence nor the response payload echoes our request/session ID.
        """
        try:
            program = parse_probe_program(payload, version)
        except ProgramDecodeError:
            # It names no slot that can be trusted, so drop every target being
            # read, but leave each read its own window.
            self.read_counts["unreadable"] += 1
            for pending_record in self._pending.values():
                pending_record.program = None
                pending_record.in_doubt = True
            return
        pending = self._pending.get(program.slot)
        if pending is None:
            self.read_counts["late"] += 1
            return
        del self._pending[program.slot]
        record = self._records.get(program.slot)
        if record is not pending or now >= pending.pending_until:
            self.read_counts["late"] += 1
            return
        record.misses = 0
        record.in_doubt = False
        if program.program_id != record.key.program_id or program.plan_id != record.key.plan_id:
            record.program = None
            self.read_counts["mismatched"] += 1
            return
        self.read_counts["matched"] += 1
        self._refused_once = False
        self._refusals = 0
        record.program = program
        record.expires_at = now + PROGRAM_MAX_AGE_SECONDS
