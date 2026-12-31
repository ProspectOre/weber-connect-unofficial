"""Per-connection scheduling for the companion socket.

The receiver does not identify requests in its replies. These estimates can defer
a send. They never establish device state, confirm a change or permit a command.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field

STATUS_INTERVAL = 10.0
# Closely spaced sends can put a real Hub another reply behind.
SEND_SPACING = 0.25
PROMPT_REPORT = 0.5
# A real Hub's capability and settings replies followed a send by at most 2.3 s.
LATE_ANSWER = 2.5
SLOW_READ_INTERVAL = 5.0
MAX_EXTRA_READS = 5
# The single-worker regression has one message in service and three waiting.
# Reserve the final space for a command or retry. Actual Hub capacity is unknown.
_IN_FLIGHT = 4
_READ_LIMIT = _IN_FLIGHT - 1
# Keep two steps of a change, each with its initial read and its extra reads.
_HISTORY = 2 * (1 + MAX_EXTRA_READS)
_MAX_TURN = 2 * STATUS_INTERVAL


@dataclass(slots=True)
class ReadPacing:
    """Traffic history for one connection. Never used to authorize a command."""

    normal_interval: float
    interval: float = field(init=False)
    fallback_interval: float = 0.0
    pushed_at: float = -math.inf
    pending_cook_reads: int = 0
    idle_cook_at: float = -math.inf
    interleaved_answer: bool = False
    paired_push: bool = False
    measuring: bool = False
    received_at_send: int = 0
    subscribed_at: float = -math.inf
    last_poll_reply_at: float = -math.inf
    retry_version: int | None = None
    tried_alternate: bool = False
    last_poll: int = 0x07
    last_auxiliary: int = 0x07
    cook_samples: deque[float] = field(default_factory=lambda: deque(maxlen=4))
    last_auxiliary_at: float = -math.inf
    _unshifted_poll: float = -math.inf
    prefer_target: bool = False
    settings_waiting: bool = False
    late_cook: bool = False
    late_answer: bool = False
    ambiguous_start: bool = False
    congested: bool = False
    draining: bool = False
    checking_recovery: bool = False
    # The socket's normal retry clock follows the newest request of each kind.
    # Keep earlier sends here too. A retry cannot remove work already in flight.
    _outbound: deque[tuple[int, float]] = field(default_factory=lambda: deque(maxlen=_HISTORY))
    _processed_at: float = -math.inf
    _service: float = 0.0
    _prompt_run: int = 0
    _current_prompt: bool = False

    def __post_init__(self) -> None:
        self.interval = self.normal_interval

    def sent(self, kind: int, now: float, *, new_check: bool) -> None:
        """Record reads and writes in the order they went out."""
        if new_check or not self._current_prompt:
            self._prompt_run = 0
        self._current_prompt = False
        self._outbound.append((kind, now))
        if kind != 0x05:
            self.last_auxiliary_at = now

    @property
    def consistent_cook(self) -> bool:
        """Three similar delays on separate turns support a shorter shared interval."""
        return (
            len(self.cook_samples) >= 3
            and max(self.cook_samples) - min(self.cook_samples) <= PROMPT_REPORT
        )

    @property
    def timely_cook(self) -> bool:
        """A cook reply that leaves half a normal turn for another read."""
        return (
            self.interval == STATUS_INTERVAL
            and bool(self.cook_samples)
            and self.cook_samples[-1] <= SLOW_READ_INTERVAL
        )

    def fast_cook_run(self, length: int) -> bool:
        return len(self.cook_samples) >= length and max(self.cook_samples) <= SLOW_READ_INTERVAL

    def observe_cook(self, delay: float) -> None:
        """Estimate a shared turn when the other read types never answer."""
        self.cook_samples.append(delay)
        if self.consistent_cook and self.interval > STATUS_INTERVAL:
            self.interval = max(STATUS_INTERVAL, max(self.cook_samples) + SEND_SPACING)
            self.late_cook = True

    def waiting_for_startup(self, first_report: float, startup_reads: int) -> bool:
        """Two pushes can mask both cook reads if the first report followed a retry."""
        return (
            self._processed_at == -math.inf
            and len(self._outbound) == startup_reads + 2
            and self.subscribed_at + STATUS_INTERVAL
            <= first_report
            < self.subscribed_at + _MAX_TURN
        )

    def follows_push_clock(self, first_gap: float, next_gap: float, delay: float) -> bool:
        """Detect unchanged report spacing across a deliberately shifted poll."""
        return (
            len(self.cook_samples) == 2
            and first_gap < _MAX_TURN
            and abs(next_gap - first_gap) <= PROMPT_REPORT
            and abs(delay - self.cook_samples[-1]) > PROMPT_REPORT
        )

    def cook_clock(
        self, *, reported_at: float, first_at: float, startup_spacing: float, silence_limit: float
    ) -> float:
        """Choose the reference point for the next ten-second cook poll."""
        samples = self.cook_samples
        if self.fast_cook_run(3):
            # Anchor to the request, so reply latency does not add up.
            # Moving one poll earlier must not bring all later reads with it.
            return max(self.idle_cook_at, self._unshifted_poll)
        gap = reported_at - first_at
        if len(samples) == 2 and gap < _MAX_TURN:
            # Wait past the next expected push, allowing for reports that
            # arrived during subscription. If that risks silence, shift
            # earlier, keeping at least a full turn between requests.
            delay = samples[-1]
            offset = max(0.0, gap - STATUS_INTERVAL) + startup_spacing
            if STATUS_INTERVAL + offset + delay < silence_limit:
                return reported_at + offset
            if gap > STATUS_INTERVAL:
                self._unshifted_poll = reported_at + STATUS_INTERVAL
                return reported_at - min(PROMPT_REPORT + startup_spacing, delay)
        return reported_at

    def can_add_read(self, startup_reads: int) -> bool:
        """Give at most every other answered poll one supporting read."""
        # With uneven replies, allow one slow turn per subscription read
        # before assuming spare capacity. A push can hide queued work.
        return (
            self.fast_cook_run(4)
            and self.idle_cook_at >= self.last_auxiliary_at + STATUS_INTERVAL
            and (
                self.consistent_cook
                or self.idle_cook_at >= self.subscribed_at + startup_reads * _MAX_TURN
            )
        )

    def report(self, *, prompt: bool, changing: bool, after_command: bool) -> None:
        """Count at most one prompt report per send, even in a burst."""
        if prompt and not self._current_prompt:
            self._prompt_run += 1
            self._current_prompt = True
            if changing and after_command and self._prompt_run >= 3:
                self._service = 0.0

    def reply(self, kind: int, now: float, *, recovered: bool = False) -> float | None:
        """Estimate progress up to the oldest corresponding read.

        Cook pushes cannot retire queued work. A late settings or capability
        reply can still inform pacing, even if too old for the request check.
        """
        for number, (sent_kind, sent_at) in enumerate(self._outbound):
            if kind == sent_kind:
                # A lost idle reply can leave every later answer paired
                # with its predecessor. After two timely idle polls, forget
                # requests at least a whole slow turn older than this poll.
                if recovered and self._outbound[-1][1] - sent_at >= _MAX_TURN:
                    continue
                for _ in range(number + 1):
                    self._outbound.popleft()
                self._processed_at = now
                return sent_at
        return None

    def _available_at(self, limit: int) -> float:
        """Account for serial work since the last observed progress.

        One slot frees per estimated service interval. An unanswered read
        might have been lost, so never defer a poll by more than a slow turn.
        """
        if not self._service or len(self._outbound) < limit:
            return -math.inf
        finish = self._processed_at
        for _, sent in self._outbound:
            finish = max(finish, sent) + self._service
        ready = finish - (limit - 1) * self._service + SEND_SPACING
        return min(ready, self._outbound[-1][1] + _MAX_TURN)

    @property
    def read_at(self) -> float:
        """Earliest supporting read that leaves space for the next command."""
        return self._available_at(_READ_LIMIT)

    @property
    def send_at(self) -> float:
        """Earliest command, retry or idle poll under pressure."""
        return self._available_at(_IN_FLIGHT)

    @property
    def busy(self) -> bool:
        return bool(self._service)

    @property
    def work_pending(self) -> bool:
        """A slow reply left more sends behind it in the history."""
        return self.busy and bool(self._outbound)

    def defer(self, delay: float) -> None:
        """Share one turn after a late reply instead of piling on more reads."""
        self._service = max(self._service, min(_MAX_TURN, delay))
        self.late_cook = True

    def start_check(self, previous: float, *, prompt_history: bool) -> None:
        """Carry a slow idle poll into the change it overlaps."""
        if (
            (self.interval > self.normal_interval or not prompt_history)
            and len(self._outbound) >= 2
            and (self.late_cook or self.late_answer)
            and (previous == -math.inf or self.idle_cook_at > previous)
        ):
            self._service = self.interval

    def missed_check(self) -> None:
        """Give the receiver a turn to drain after a missed check beside a poll."""
        if len(self._outbound) >= _READ_LIMIT:
            self._service = _MAX_TURN

    def _repeated_replies(self, after_question: bool, pushes: int) -> bool:
        # A retry can coincide with one old answer. Require a longer run if
        # there was no intervening read to bring out a held reply.
        if after_question:
            return self._prompt_run > 3
        return self._prompt_run >= 3 or (
            self._prompt_run >= 2 and pushes > 1 and len(self._outbound) >= _READ_LIMIT
        )

    def answered(
        self,
        now: float,
        oldest: float,
        *,
        first: float,
        last: float,
        after_question: bool,
        startup: bool,
        pushes: int,
        extra_reads: int,
    ) -> None:
        """Separate a steady service delay from replies held across sends."""
        prompt = 0 < now - last <= PROMPT_REPORT
        if prompt and oldest < first:
            # A retried background read may have been lost. Its age is
            # not a measurement of the speed of this new check.
            return
        if last == first and not self._outbound:
            # No intervening send. This is our best estimate for a single read.
            delay = now - first
            self._service = delay if SLOW_READ_INTERVAL < delay <= _MAX_TURN else 0.0
        elif prompt and self._repeated_replies(after_question, pushes):
            self._service = 0.0
        elif (
            now - oldest > LATE_ANSWER
            and last > oldest
            and not startup
            and not self.paired_push
            and (not prompt or not after_question or extra_reads <= 1)
        ):
            self.defer(now - oldest)

    def followup_answer(self) -> None:
        """The second prompt answer after a retry can release the reservation."""
        if self._prompt_run >= 2:
            self._service = 0.0

    def caught_up(self) -> None:
        """A faster turn does not erase work still queued behind it."""
        if not self._outbound:
            self._service = 0.0

    def resume(self) -> None:
        """Release backpressure after a timely reply to a fresh question."""
        self.measuring = False
        self.interval = self.normal_interval
        self.fallback_interval = 0.0
        self.late_cook = self.late_answer = self.ambiguous_start = False
        self.congested = self.draining = self.checking_recovery = False
        self.caught_up()
