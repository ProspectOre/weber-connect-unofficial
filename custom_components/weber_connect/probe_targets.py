"""Read each probe session's program once and keep its targets for the session."""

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

# How long the Weber app waits for a reply.
READ_WINDOW_SECONDS = 30.0
MAX_RETRY_SECONDS = 300.0
# The Weber app never reads a program twice, because a changed target gets new IDs.
# That was seen on a real Hub only, so look again in case another device differs.
RECHECK_SECONDS = 60.0
# The Weber app keeps showing the target of a finished cook.
TARGET_SESSION_STATES = ACTIVE_SESSION_STATES | {"COMPLETE"}


@dataclass(frozen=True, slots=True)
class _SessionKey:
    session_id: int
    program_id: str
    plan_id: int


@dataclass(slots=True)
class _Record:
    slot: int
    key: _SessionKey
    program: ProbeProgram | None = None
    asked_at: float = 0.0
    read_after: float = 0.0
    # When a reply to the last read stops being accepted.
    reply_until: float = 0.0
    reads: int = 0
    # Reads in a row that failed.
    misses: int = 0


class ProbeTargets:
    """Keep what each session's program says, reading one slot at a time.

    Replies and errors don't say which request they answer. With one read open,
    a failure always belongs to that read. Every failure is handled the same way:
    keep what is already known and ask again later.
    """

    def __init__(self) -> None:
        self._records: dict[int, _Record] = {}
        # Kept until its reply or the end of its window, even if the session ends
        # first, so that the reply can't be taken for the next session's.
        self._reading: _Record | None = None
        # When each slot's last read ends its window, if it had no reply yet.
        self._reserved_until: dict[int, float] = {}
        self._boot_count: int | None = None
        self.read_counts = dict.fromkeys(
            ("requested", "matched", "mismatched", "late", "unreadable", "unanswered", "refused"),
            0,
        )

    def clear(self) -> None:
        """Forget everything, because sessions may have changed unseen."""

        self._records.clear()
        self._reading = None
        self._reserved_until.clear()

    def apply(self, probes: list[dict[str, Any]], version: int, boot_count: int | None) -> None:
        """Follow the reported sessions and fill in the targets known for them."""

        if boot_count is not None:
            if self._boot_count not in (None, boot_count):
                # A restarted device can give a new session the IDs of an old one.
                self.clear()
            self._boot_count = boot_count
        active: dict[int, _Record] = {}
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
                version < SUPPORTED_PROGRAM_VERSIONS[0]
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
                record = _Record(slot, key)
            active[slot] = record
            self._apply_record(probe, record, step_id)
        self._records = active

    def refresh(self, probes: list[dict[str, Any]]) -> None:
        """Apply cached answers to a copy of the latest cook's probe rows."""
        for probe in probes:
            slot = probe.get("slot_index")
            record = self._records.get(slot) if type(slot) is int else None
            program_id = probe.get("program_id_hex")
            if (
                record is None
                or not isinstance(program_id, str)
                or record.key.session_id != probe.get("session_id")
                or record.key.program_id != program_id.replace(":", "")
                or record.key.plan_id != probe.get("plan_id")
                or type(probe.get("step_id")) is not int
            ):
                continue
            self._apply_record(probe, record, probe["step_id"])

    @classmethod
    def _apply_record(cls, probe: dict[str, Any], record: _Record, step_id: int) -> None:
        probe["target_temperature_c"] = None
        probe["target_lower_temperature_c"] = None
        probe["target_upper_temperature_c"] = None
        if record.program is None:
            return
        targets = record.program.targets
        if step_id not in targets and targets and probe["state"] == "COMPLETE":
            step_id = next(reversed(targets))
        target = targets.get(step_id)
        if target is not None:
            cls._apply(probe, target)

    @staticmethod
    def _apply(probe: dict[str, Any], target: ProbeTarget) -> None:
        if target.lower_c is None or target.lower_c == target.upper_c:
            probe["target_temperature_c"] = target.upper_c
        else:
            probe["target_lower_temperature_c"] = target.lower_c
            probe["target_upper_temperature_c"] = target.upper_c

    def next_read(
        self, now: float, *, first_only: bool = False, slot: int | None = None
    ) -> int | None:
        """Open the read that has waited longest, if none is open.

        With first_only, leave out sessions that were already asked about.
        """

        if self._reading is not None:
            if now < self._reading.reply_until:
                return None
            self._failed("unanswered")
        due = [
            record
            for record in self._records.values()
            if now >= max(record.read_after, self._reserved_until.get(record.slot, 0.0))
            and (slot is None or record.slot == slot)
            and not (first_only and record.reads)
        ]
        if not due:
            return None
        record = self._reading = min(due, key=lambda record: record.read_after)
        record.asked_at = now
        record.reads += 1
        record.reply_until = self._reserved_until[record.slot] = now + READ_WINDOW_SECONDS
        self.read_counts["requested"] += 1
        return record.slot

    def _failed(self, outcome: str) -> None:
        """Close the open read and ask again later, more slowly each time."""

        self.read_counts[outcome] += 1
        record, self._reading = self._reading, None
        if record is not None:
            record.misses += 1
            delay = READ_WINDOW_SECONDS * 2 ** min(record.misses - 1, 8)
            record.read_after = record.asked_at + min(delay, MAX_RETRY_SECONDS)

    @property
    def read_pending(self) -> bool:
        """Whether a program read still awaits its response."""
        return self._reading is not None

    def unreadable(self, slot: int) -> bool:
        """Whether the last finished read of this slot's session failed."""

        record = self._records.get(slot)
        return record is not None and record.misses > 0

    def refused(self, now: float) -> bool:
        """Whether an error can be the answer to the open read, which then failed.

        If the error was for something else, the reply is still accepted.
        """
        if self._reading is None or now >= self._reading.reply_until:
            return False
        self._failed("refused")
        return True

    def receive(self, payload: bytes, version: int, now: float) -> float | None:
        """Keep a matching program and return the wait for the current read."""

        try:
            program = parse_probe_program(payload, version)
        except ProgramDecodeError:
            self._failed("unreadable")
            return None
        self._reserved_until.pop(program.slot, None)
        reading = self._reading
        record = self._records.get(program.slot)
        if record is None or now >= record.reply_until:
            self.read_counts["late"] += 1
            if reading is not None and reading.slot == program.slot and reading is not record:
                self._reading = None
            return None
        if program.program_id != record.key.program_id or program.plan_id != record.key.plan_id:
            if reading is record:
                self._failed("mismatched")
            return None
        self.read_counts["matched"] += 1
        if reading is record:
            self._reading = None
        record.program = program
        record.reply_until = 0.0
        record.misses = 0
        record.read_after = now + RECHECK_SECONDS
        return now - record.asked_at if reading is record else None
