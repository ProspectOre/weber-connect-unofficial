"""Persistent Weber companion WebSocket transport."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import ssl
import statistics
import struct
import time
from collections import OrderedDict, deque
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from homeassistant.core import HomeAssistant
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import InvalidStatus

from .alerts import ALERT_MESSAGE, Alert, parse_alert
from .capabilities import (
    TemperatureLimits,
    parse_probe_limits,
    parse_reported_controls,
)
from .const import CLOUD_OFFLINE_RETAINED_KEYS, CLOUD_READING_MAX_AGE, MAX_PROBE_SLOTS
from .cook_commands import CookCommand, StartProbeTarget, encode_cook_command
from .cook_controls import (
    ANSWER_TIMEOUT,
    PLAN_READ_INTERVAL,
    CommandNotSentError,
    CookControls,
)
from .options import ControlAccess
from .probe_targets import ProbeTargets
from .programs import (
    NEWEST_PROGRAM_VERSION,
    PROBE_SESSION,
    PROGRAM_REQUEST,
    PROGRAM_RESPONSE,
    SUPPORTED_PROGRAM_VERSIONS,
)
from .read_pacing import (
    LATE_ANSWER,
    MAX_EXTRA_READS,
    PROMPT_REPORT,
    SEND_SPACING,
    SLOW_READ_INTERVAL,
    STATUS_INTERVAL,
    ReadPacing,
)
from .report_clock import clock_is_newer
from .saber_frames import (
    discard_stale_update_details,
    parse_appliance_status_payload,
    parse_cook_session_status_payload,
    parse_error_payload,
    parse_tlv,
)
from .weber_cloud import WeberCloudAuthError, WeberCloudTokenError

LOGGER = logging.getLogger(__name__)

SOCKET_PATH = "/2/messaging/websocket/companion"
ROUTING_HEADER_LENGTH = 35
TRANSPORT_HEADER_LENGTH = 6
MESSAGE_VERSION = 10
# Status/capability reads have no payload. Program reads below permit only a
# physical probe selector. Cook commands have their own typed path and are not
# telemetry requests; settings and every other command remain forbidden.
READ_ONLY_REQUEST_TYPES = frozenset({0x05, 0x07, 0x0E})
# Treat the hub as silent when no cook report arrives for this long. The reads
# continue on the same socket. A late report is an error only once the last
# reading reaches CLOUD_READING_MAX_AGE, when the coordinator clears it.
HUB_SILENCE_LIMIT = 15.0
# Bound opening a socket, or a send that a stalled socket never accepts.
REQUEST_TIMEOUT = 30.0
OPEN_TIMEOUT = 12.0
FUEL_STATUS_MAX_AGE = 60.0
FUEL_STATUS_TAGS = {"fuel_level": 20, "fuel_percent": 27}
RECONNECT_DELAYS = (1.0, 2.0, 5.0, 10.0, 30.0)
# When no socket can be opened at all, the hub cannot be overloaded by a retry.
CONNECT_RETRY_LIMIT = 10.0
# Lead with cook status, so the first reading comes as early as it can.
SUBSCRIPTION_READS = (0x05, 0x0E, 0x07)
CAPABILITIES_RESPONSE = 0x88
# The same alert message again within this time is a repeat, not a new alert.
ALERT_REPEAT_SECONDS = 60.0
# Beyond this many alerts in that time, the oldest are forgotten first.
MAX_RECENT_ALERTS = 256
# How long a hub gets to show that it takes requests, before a command is sent.
# A real Hub often answered only once the next message was sent to it, so leave time to repeat
# the question twice. Repeating it sooner than ANSWER_TIMEOUT makes a slow hub lose messages.
REQUEST_CHECK_TIMEOUT = 25.0
# Capabilities that arrive longer than this after our last question are not an answer to it.
ANSWER_MATCH_WINDOW = 15.0
# A hub that reports for this long without answering is no longer expected to answer.
ANSWER_MEMORY = 3600.0
# One answer can be meant for the Weber app, so two of our questions in a row must be answered.
ANSWERS_NEEDED = 2
# Judge that by the median of this many recent answers. One can come late or by chance.
ANSWERS_REMEMBERED = 5
# Space extra reads in case each send releases an older reply.
EXTRA_READ_INTERVAL = 1.0
# Ask again for lost capabilities after this long, doubling up to the maximum.
CAPABILITIES_RETRY = 2 * STATUS_INTERVAL
MAX_CAPABILITIES_RETRY = 300.0

StatusCallback = Callable[[dict[str, Any]], None]
ErrorCallback = Callable[[str], None]
AlertCallback = Callable[[Alert], None]


class WeberCloudSocketError(RuntimeError):
    """The companion WebSocket rejected or returned an invalid message."""


class WeberCloudCredentialError(WeberCloudSocketError):
    """The generated companion credential is no longer accepted."""


class WeberCloudRequestRejected(WeberCloudSocketError):
    """The controller returned an error for a routed appliance request."""


@dataclass(frozen=True, slots=True)
class RoutedMessage:
    """One decoded companion-routing envelope."""

    source_id: str
    target_id: str
    sequence: int
    message_version: int
    type_value: int
    payload: bytes


def decode_routed_message(data: bytes) -> RoutedMessage:
    """Decode Weber's routing, transport, and appliance headers."""

    minimum = ROUTING_HEADER_LENGTH + TRANSPORT_HEADER_LENGTH + 2
    if len(data) < minimum:
        raise WeberCloudSocketError("Cloud socket message is too short.")
    if data[0] != 1:
        raise WeberCloudSocketError(f"Unsupported routing version {data[0]}.")
    if data[1] not in {1, 2} or data[18] not in {1, 2}:
        raise WeberCloudSocketError("Cloud socket routing header is invalid.")
    source_id = data[2:18].hex()
    target_id = data[19:35].hex()
    sequence, length = struct.unpack_from("<IH", data, ROUTING_HEADER_LENGTH)
    body = data[ROUTING_HEADER_LENGTH + TRANSPORT_HEADER_LENGTH :]
    if len(body) != length:
        raise WeberCloudSocketError(
            f"Cloud socket transport length mismatch ({length} != {len(body)})."
        )
    return RoutedMessage(
        source_id=source_id,
        target_id=target_id,
        sequence=sequence,
        message_version=body[0],
        type_value=body[1],
        payload=body[2:],
    )


def encode_routed_message(
    companion_id: str,
    appliance_id: str,
    sequence: int,
    type_value: int,
    payload: bytes = b"",
    *,
    message_version: int = MESSAGE_VERSION,
) -> bytes:
    """Build the official v2 targeted-companion WebSocket envelope."""

    try:
        source = bytes.fromhex(companion_id)
        target = bytes.fromhex(appliance_id)
    except ValueError as exc:
        raise ValueError("Companion and appliance IDs must be hexadecimal.") from exc
    if len(source) != 16 or len(target) != 16:
        raise ValueError("Companion and appliance IDs must each be 16 bytes.")
    appliance = bytes([message_version & 0xFF, type_value & 0xFF]) + payload
    routing = bytes([1, 2]) + source + bytes([2]) + target
    transport = struct.pack("<IH", sequence & 0xFFFFFFFF, len(appliance))
    return routing + transport + appliance


class WeberCloudSession:
    """Own one asynchronous companion WebSocket for a config entry."""

    def __init__(
        self,
        hass: HomeAssistant,
        cloud_client: Any,
        appliance_id: str,
        *,
        message_version: int | None = None,
        known_to_answer: bool = False,
        timeout: float = OPEN_TIMEOUT,
        request_timeout: float = REQUEST_TIMEOUT,
        send_spacing: float = SEND_SPACING,
    ) -> None:
        self.hass = hass
        self.cloud_client = cloud_client
        self.appliance_id = appliance_id
        # Entries predating version storage used version 10 for cloud reads.
        self.message_version = (
            message_version
            if type(message_version) is int and message_version in SUPPORTED_PROGRAM_VERSIONS
            else MESSAGE_VERSION
        )
        self._alternate_status_version: int | None = (
            MESSAGE_VERSION if self.message_version != MESSAGE_VERSION else None
        )
        self._confirmed_status_version: int | None = None
        # Read negotiation survives reconnects. Command approval does not.
        self._confirmed_read_version: int | None = None
        self.timeout = timeout
        self.request_timeout = request_timeout
        self.send_spacing = send_spacing
        self._connection: ClientConnection | None = None
        self._wake_future: asyncio.Future[str | None] | None = None
        self.relay_at_connect: dict[str, str] | None = None
        self._sequence = 1
        # When each kind of read was last sent, until the hub answers it.
        self._unanswered: dict[int, float] = {}
        self._subscribed = False
        self._closed = False
        self._wake = asyncio.Event()
        self._receive_window: asyncio.Timeout | None = None
        self.received_types: list[int] = []
        self.received_messages = 0
        self.ignored_messages = 0
        self.received_cook_statuses = 0
        self.malformed_cook_statuses = 0
        self.duplicate_cook_statuses = 0
        self._last_clocked_cook_report: RoutedMessage | None = None
        self._last_cook_clock: tuple[int, int] | None = None
        self._last_clock_received_at = 0.0
        self._late_clock: tuple[int, int] | None = None
        self._clock_readings_only = False
        self.partial_callback: StatusCallback | None = None
        self._partial_cook_status: dict[str, Any] | None = None
        self._partial_cook_at: float | None = None
        self.alert_callback: AlertCallback | None = None
        self._recent_alerts: OrderedDict[tuple[int, int, bytes], float] = OrderedDict()
        self.sent_requests = 0
        # When a cook report last arrived or was last asked for.
        self._cook_activity_at = 0.0
        self._pacing = ReadPacing(STATUS_INTERVAL)
        self._last_report_at: float | None = None
        self._reads_rejected = False
        # Whether this device is known to answer a capability read over the cloud.
        self._known_to_answer = known_to_answer
        # How many more answers in a row it takes to believe that. A lost question starts again.
        self._answers_needed = ANSWERS_NEEDED
        self.answer_callback: Callable[[bool], object] | None = None
        # How long the hub has gone on reporting since it last answered one.
        self._reported_unanswered = 0.0
        self._last_send_at = -math.inf
        self._last_was_command = False
        self._extra_read_at = math.inf
        self._extra_reads_left: int | None = None
        # How long after our latest message, whatever it was, each recent answer came.
        self._answer_delays: deque[float] = deque(maxlen=ANSWERS_REMEMBERED)
        self._pushed_reports = 0
        self._uneven_replies = False
        self._first_asked_at = -math.inf
        self._check_sent = False
        # Whether this change's check was answered only after a later message.
        self._hub_behind = False
        self._last_cook_request = -math.inf
        self._first_independent_at = math.inf
        self._request_answered = asyncio.Event()
        self.capabilities_received: bool
        self._capabilities_due_at: float
        self._capabilities_retry: float
        self._forget_capabilities()
        # True after a report that the hub is not connected.
        self._hub_away = False
        # True after silence, until the hub sends any report.
        self._hub_silent = False
        self.last_failure_phase: str | None = None
        self.receive_timeouts: list[dict[str, Any]] = []
        self._receive_window_types: list[int] = []
        self._receive_window_connections: list[dict[str, str | None]] = []
        self._auxiliary_answered = False
        self._counts_at_report = (0, 0, 0, 0)
        self.error_kind = "connection"
        self.last_error_type: str | None = None
        self.socket_connections = 0
        self.fast_recoveries = 0
        self._fast_recovery_pending = False
        self.subscription_renewals = 0
        self.cook_only_retries = 0
        self._appliance_status: dict[str, Any] = {}
        self._probe_targets = ProbeTargets()
        self._program_version = MESSAGE_VERSION
        # The start whose target the waiting change asked for.
        self._read_for_change: StartProbeTarget | None = None
        self._target_read_due = False
        # The reason given for the last refused target read.
        self.program_read_error: str | None = None
        self.controls = CookControls(self)
        self._known_probe_limits: tuple[TemperatureLimits, ...] = ()
        self.sent_cook_commands = 0
        self._fuel_sample_times: dict[str, float] = {}
        self._fuel_inherited_fields: set[str] = set()
        self.fuel_level_reports = 0
        self.fuel_level_unknown_reports = 0
        self.fuel_level_changes = 0
        self._last_reported_fuel_level: str | None = None
        self._recovery_started_at: float | None = None
        # When the current socket delivered its first cook report.
        self._reporting_since: float | None = None
        self.last_recovery_seconds: float | None = None
        self.max_recovery_seconds: float | None = None
        self.fuel_level_code_counts = {
            **{str(code): 0 for code in range(6)},
            "reserved": 0,
        }
        self.fuel_level_invalid_field_count = 0

    @property
    def program_read_counts(self) -> dict[str, int]:
        return dict(self._probe_targets.read_counts)

    @property
    def reports_carry_uptime(self) -> bool:
        """Whether the last cook report shows when the device made it."""

        return self._last_clocked_cook_report is not None

    @property
    def cook_received_at(self) -> float | None:
        """When the latest accepted cook report arrived, even if it repeats a device time."""

        return self._partial_cook_at

    @property
    def cook_commands_ready(self) -> bool:
        """Whether this socket is receiving reports from a Hub that is on."""

        return (
            self._connection is not None
            and self._reporting_since is not None
            and self._confirmed_status_version == self.message_version
            and not self._hub_away
            and not self._hub_silent
            and self._appliance_status.get("device_state") != "off"
        )

    def _next_sequence(self) -> int:
        value = self._sequence
        self._sequence = 1 if value >= 0xFFFFFFFF else value + 1
        return value

    async def _async_connect(self) -> ClientConnection:
        connection = self._connection
        if connection is not None:
            return connection
        self.relay_at_connect = None
        ssl_context = await self.hass.async_add_executor_job(ssl.create_default_context)
        try:
            token = await self.hass.async_add_executor_job(self.cloud_client.token)
            relay_checked = renewed = False
            while connection is None:
                try:
                    if not relay_checked:
                        await self._async_check_relay()
                        relay_checked = True
                    connection = await self._async_open_socket(token, ssl_context)
                except WeberCloudTokenError:
                    # Weber can revoke a bearer token before it expires. Only a
                    # refusal of a fresh one says anything about the stored
                    # credential. Repeat only the refused step: a second slow
                    # relay check could use up the time left to learn that.
                    if renewed:
                        raise
                    renewed = True
                    LOGGER.debug("Weber refused the bearer token; requesting a new one")
                    token = await self.hass.async_add_executor_job(self.cloud_client.authenticate)
        except WeberCloudAuthError as exc:
            raise WeberCloudCredentialError(
                "Weber rejected Home Assistant's private companion credential."
            ) from exc
        self._connection = connection
        self._subscribed = False
        self.socket_connections += 1
        return connection

    async def _async_check_relay(self) -> None:
        """Wake the relay. Only a refused credential stops the socket from opening."""

        try:
            relay_state = await self._async_wake_messaging()
        except WeberCloudAuthError:
            raise
        except Exception:
            LOGGER.debug("Cloud messaging wake-up failed", exc_info=True)
            return
        if relay_state is not None:
            self.relay_at_connect = {
                "state": relay_state,
                "checked_at": datetime.now(timezone.utc).isoformat(),
            }

    async def _async_open_socket(self, token: str, ssl_context: ssl.SSLContext) -> ClientConnection:
        """Open one socket and tell a refused token from a refused credential."""

        try:
            return await connect(
                f"wss://{self.cloud_client.messaging_host}{SOCKET_PATH}",
                additional_headers={"Authorization": f"Bearer {token}"},
                user_agent_header=self.cloud_client.user_agent,
                open_timeout=self.timeout,
                ping_interval=40,
                ping_timeout=20,
                close_timeout=3,
                compression=None,
                max_size=1024 * 1024,
                proxy=None,
                ssl=ssl_context,
            )
        except InvalidStatus as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status == 401:
                raise WeberCloudTokenError("Weber cloud returned HTTP 401") from exc
            if status == 403:
                raise WeberCloudAuthError("Weber cloud returned HTTP 403") from exc
            raise

    async def _async_wake_messaging(self) -> str | None:
        """Share a still-running executor wake request after async cancellation."""

        wake_future = self._wake_future
        if wake_future is None:
            wake_future = asyncio.ensure_future(
                self.hass.async_add_executor_job(
                    self.cloud_client.wake_messaging,
                    self.appliance_id,
                )
            )
            self._wake_future = wake_future

            def clear_wake(done: asyncio.Future[Any]) -> None:
                if self._wake_future is done:
                    self._wake_future = None
                if not done.cancelled():
                    done.exception()

            wake_future.add_done_callback(clear_wake)
        return await asyncio.shield(wake_future)

    async def _async_close_connection(self) -> None:
        connection, self._connection = self._connection, None
        self._subscribed = False
        self._reporting_since = None
        self._confirmed_status_version = None
        self._last_cook_clock = None
        self._late_clock = None
        self._clock_readings_only = False
        self._partial_cook_status = None
        self._partial_cook_at = None
        self._reads_rejected = False
        self._forget_capabilities()
        self._hub_away = False
        self._hub_silent = False
        self._forget_questions()
        self._target_read_due = False
        self.controls.connection_closed()
        self._probe_targets.clear()
        # Only fuel carried across a socket change has a 60-second lifetime.
        # Current cloud status must be reported again on the new connection.
        self._fuel_inherited_fields.update(self._fuel_sample_times)
        self._expire_inherited_fuel()
        self._appliance_status = {
            key: self._appliance_status[key]
            for key in (*CLOUD_OFFLINE_RETAINED_KEYS, *self._fuel_sample_times)
            if key in self._appliance_status
        }
        if connection is not None:
            try:
                await connection.close()
            except Exception:
                LOGGER.debug("Could not close cloud socket cleanly", exc_info=True)

    def _expire_inherited_fuel(self) -> None:
        """Check each inherited sample against its original reporting time."""

        for key in self._fuel_inherited_fields.copy():
            if time.monotonic() - self._fuel_sample_times[key] >= FUEL_STATUS_MAX_AGE:
                self._clear_fuel_field(key)

    def _clear_fuel_field(self, key: str) -> None:
        self._appliance_status.pop(key, None)
        self._fuel_sample_times.pop(key, None)
        self._fuel_inherited_fields.discard(key)

    async def _async_send(
        self,
        type_value: int,
        payload: bytes = b"",
        *,
        message_version: int = MESSAGE_VERSION,
    ) -> int:
        # Reject before connecting, waking the hub, or allocating a sequence.
        if (
            type(type_value) is not int
            or type(payload) is not bytes
            or type(message_version) is not int
            or message_version not in SUPPORTED_PROGRAM_VERSIONS
            or not (
                (type_value in READ_ONLY_REQUEST_TYPES and payload == b"")
                or (
                    type_value == PROGRAM_REQUEST
                    and len(payload) == 2
                    and payload[0] == PROBE_SESSION
                    and payload[1] < MAX_PROBE_SLOTS
                )
            )
        ):
            raise WeberCloudSocketError("Only supported telemetry requests are permitted.")
        try:
            connection = await self._async_connect()
        except Exception:
            self.last_failure_phase = "connect"
            raise
        return await self._async_write(connection, type_value, payload, message_version)

    def target_unreadable(self, slot: int) -> bool:
        """Whether a new target in this slot could not be read back."""

        return self._probe_targets.unreadable(slot)

    async def _async_read_next_target(self, *, idle_turn: bool = False) -> bool:
        """Send one due program read. Return whether it took this turn."""

        # A refusal during a change would end it, so only ask what the change needs.
        changing = self.controls.changing
        wanted = self.controls.confirming_probe
        if not changing and not idle_turn:
            # An early push cannot prove that even one of the three
            # subscription reads has left the queue.
            still_starting = not self._answer_delays and 0x07 in self._unanswered
            if self._idle_backoff or still_starting:
                return False
        if changing and wanted is None:
            return False
        slot = self._probe_targets.next_read(time.monotonic(), first_only=changing, slot=wanted)
        if slot is not None:
            if self._extra_reads_left is not None:
                self._extra_reads_left = MAX_EXTRA_READS
            self._read_for_change = self.controls.starting_plan
            await self._async_send(
                PROGRAM_REQUEST,
                bytes([PROBE_SESSION, slot]),
                message_version=self._program_version,
            )
            return True
        return False

    async def async_send_cook_command(self, command: CookCommand) -> None:
        """Send one command over the socket that is already open, or refuse."""

        connection = self._connection
        if connection is None or not self.cook_commands_ready:
            raise CommandNotSentError("The Hub is not connected.")
        type_value, payload = encode_cook_command(command, self.message_version)
        await self._async_write(
            connection, type_value, payload, self.message_version, command=command
        )
        self.sent_cook_commands += 1

    async def async_request_cook_report(self) -> None:
        """Ask for a cook report without opening a socket."""

        await self._async_read_open_socket(0x05)

    async def async_request_settings_report(self) -> None:
        """Ask for the Hub's settings without opening a socket."""

        await self._async_read_open_socket(0x07)

    @asynccontextmanager
    async def extra_status_reads(self) -> AsyncIterator[None]:
        """Let the socket's normal read loop help a pending change.

        On a working Hub we saw cook reports after each question but no capabilities
        until more requests went out. The change lock allows only one wait at a time.
        Ending it removes the deadline without leaving a separate writer running.
        """

        self._start_read_wait()
        try:
            yield
        finally:
            self._extra_reads_left = None
            self._extra_read_at = math.inf
            self._pacing.settings_waiting = False

    def _start_read_wait(self) -> None:
        """Renew the step budget without forgetting a potentially queued read."""

        if not self._slow_receiver and not self._uneven_replies:
            self._last_cook_request = -math.inf
        self._pushed_reports = 0
        self._extra_reads_left = MAX_EXTRA_READS

    def _note_late_subscription(self, oldest: float | None, received_at: float) -> None:
        """An old subscription answer can expose a queue masked by cook pushes."""
        pacing = self._pacing
        if (
            oldest is not None
            and oldest <= pacing.subscribed_at
            and not self.controls.changing
            and not self._answer_delays
            and self._reporting_since is not None
            and self._last_report_at != self._reporting_since
            and received_at > pacing.subscribed_at + 2 * STATUS_INTERVAL
            and received_at > self._last_send_at + PROMPT_REPORT
        ):
            # The subscription sent a single cook read before both of these
            # questions. Multiple reports before the first reply cannot all
            # represent progress through our reads.
            pacing.defer(2 * STATUS_INTERVAL)
            pacing.interval = 2 * STATUS_INTERVAL

    def _observe_idle_turn(self, sent: float, received_at: float) -> None:
        """Follow a further slowdown even when reads already alternate.

        When the next poll went out before the previous one answered, measure
        from the more recent of that poll and the previous reply. Time spent
        waiting behind earlier work is not the cost of a single next turn.
        """
        pacing = self._pacing
        service = received_at - max(sent, pacing.last_poll_reply_at, self._last_report_at or 0.0)
        pacing.last_poll_reply_at = received_at
        if (
            not self.controls.changing
            and self._reporting_since is not None
            and self._idle_backoff
            and not pacing.measuring
            and sent > pacing.subscribed_at
            and sent < self._last_send_at
            and service > pacing.interval
        ):
            pacing.interval = min(2 * STATUS_INTERVAL, service)

    def _try_shorter_turn(self, kind: int, sent: float, received_at: float) -> None:
        """Try a shorter shared turn once the receiver catches up.

        Two turns must fit before the current reading expires. A prompt
        push can conceal a queued cook read, so on a link with pushes
        require both cook and auxiliary polls to have answered quickly.
        """
        pacing = self._pacing
        delay = received_at - sent
        self._observe_idle_turn(sent, received_at)
        # Retire the fallback after the next successful normal turn.
        # An outstanding capability read could still be using that turn.
        if (
            pacing.fallback_interval
            and pacing.interval == STATUS_INTERVAL
            and kind == pacing.last_poll
            and 0x0E not in self._unanswered
            and delay <= STATUS_INTERVAL
            and not self.controls.changing
        ):
            pacing.fallback_interval = 0.0
        if (
            self.controls.changing
            or not (pacing.interval > STATUS_INTERVAL or pacing.draining)
            or not 0 < delay < HUB_SILENCE_LIMIT - SEND_SPACING
        ):
            return
        # If a settings poll went out first, its answer measures the
        # slowdown before a cook retry can obscure it. Keep sharing a
        # turn, but use the measured time for the next pair of polls.
        if (
            kind == 0x07
            and pacing.measuring
            and sent < self._unanswered.get(0x05, -math.inf)
            and delay >= STATUS_INTERVAL
        ):
            pacing.measuring = False
            pacing.interval = delay + SEND_SPACING
            return
        if (
            pacing.last_poll != kind
            or sent != self._last_send_at
            or 0x05 in self._unanswered
            or 0x07 in self._unanswered
        ):
            return
        if kind != 0x05:
            if self._last_report_at is None or self._last_report_at <= self._last_cook_request:
                return
            if received_at - pacing.pushed_at <= CLOUD_READING_MAX_AGE and (
                self._last_report_at - self._last_cook_request > SLOW_READ_INTERVAL
                or delay > SLOW_READ_INTERVAL
            ):
                return
            pacing.draining = False
            if delay <= SLOW_READ_INTERVAL:
                pacing.caught_up()
        elif received_at - pacing.pushed_at <= CLOUD_READING_MAX_AGE:
            return
        # Leave room for an answer on the turn boundary. Restore the old
        # interval if the next turn is missed.
        pacing.fallback_interval = max(pacing.fallback_interval, pacing.interval)
        pacing.interval = max(STATUS_INTERVAL, delay + SEND_SPACING)
        pacing.late_cook = True
        self._end_receive_window()

    def _note_answer(self, kind: int, received_at: float) -> None:
        """Remember how long after our last message an answer we were waiting for came."""

        if (sent := self._unanswered.pop(kind, None)) is not None:
            # A slow settings reply during a check is evidence of queued
            # work even if the next capability reply appears prompt.
            if (
                kind == 0x07
                and self._extra_reads_left is not None
                and 0x0E in self._unanswered
                and received_at - sent > LATE_ANSWER
                and received_at - self._last_send_at > PROMPT_REPORT
            ):
                self._pacing.congested = True
                self._extra_read_at = math.inf
            # A retry can make the older settings reply look prompt.
            if (
                kind == 0x07
                and self._extra_reads_left is not None
                and received_at - sent > SLOW_READ_INTERVAL
                and (0x0E in self._unanswered or self._uneven_replies)
                and (
                    received_at - self._last_send_at > PROMPT_REPORT
                    or (
                        received_at - sent > ANSWER_MATCH_WINDOW
                        and self._last_send_at == self._unanswered.get(0x0E)
                    )
                )
            ):
                self._pacing.defer(received_at - sent)
            self._try_shorter_turn(kind, sent, received_at)
            # Independent reports can mask a slow cook read. When two
            # reads per turn would outrun the Hub, share the next turn.
            sharing = (
                self._slow_receiver
                and received_at - self._pacing.pushed_at <= CLOUD_READING_MAX_AGE
            )
            self._pacing.late_answer = (
                not self.controls.changing
                and received_at - sent > (SLOW_READ_INTERVAL if sharing else ANSWER_TIMEOUT)
                and received_at - self._last_send_at > PROMPT_REPORT
            )
            if (
                received_at - sent <= PROMPT_REPORT
                and self._answers_promptly
                and not self.controls.changing
                # An older cook poll can still be queued after the latest
                # one appeared to answer. Avoid splitting the turns again.
                and not (
                    self._pacing.pending_cook_reads
                    and self._idle_backoff
                    and not self._startup_samples_only
                    and 0x05 not in self._unanswered
                )
            ):
                if self._pacing.measuring:
                    self._end_receive_window()
                self._pacing.resume()
            if not self._answer_delays and self._probe_targets.has_sessions:
                # Revisit any probe reported before the first subscription answer.
                self._target_read_due = True
                self._end_receive_window()
            # A requested answer arriving just after an intervening send
            # is a stronger pacing signal than two prompt cook reports.
            # A settings confirmation belongs to the change itself.
            if kind == 0x0E or not self.controls.changing:
                self._pacing.interleaved_answer = (
                    received_at - self._last_send_at <= PROMPT_REPORT
                    and (
                        sent < self._last_send_at
                        or (self._check_sent and self._first_asked_at < sent)
                    )
                )
            self._answer_delays.append(received_at - self._last_send_at)
            self._uneven_replies = False
            self._pushed_reports = 0

    @property
    def _answers_promptly(self) -> bool:
        """Whether recent answers came soon after our latest message.

        One late answer doesn't outweigh the rest, unless it is so late that the Hub may
        just have become slow.
        """

        delays = self._answer_delays
        return (
            bool(delays)
            and statistics.median(delays) <= PROMPT_REPORT
            and max(delays) <= LATE_ANSWER
        )

    @property
    def _startup_samples_only(self) -> bool:
        # The subscription itself can supply two answers before the first
        # regular poll. Cook pushes alone cannot establish a service rate.
        return len(self._answer_delays) <= 2

    @property
    def _overlapping_poll(self) -> bool:
        """A recent idle cook read may still be queued despite a push."""
        return (
            self._extra_reads_left is not None
            and self._unanswered.get(0x0E) == self._first_asked_at
            and not self._startup_samples_only
            and not self._pacing.interleaved_answer
            and 0 < self._first_asked_at - self._pacing.idle_cook_at <= EXTRA_READ_INTERVAL
        )

    @property
    def _slow_receiver(self) -> bool:
        return (
            self._pacing.congested
            or self._overlapping_poll
            or sum(delay > PROMPT_REPORT for delay in self._answer_delays) >= 2
            or (self._pushed_reports > 1 and not self._answers_promptly)
        )

    @property
    def _cook_read_interval(self) -> float:
        """How long to leave a Hub that may be slow before the next cook read."""

        catching_up = self._hub_behind and self._answers_promptly
        if not catching_up and (
            self._slow_receiver or self._uneven_replies or self._pushed_reports > 1
        ):
            return ANSWER_TIMEOUT
        return 0.0

    def _note_prompt_report(self, received_at: float) -> None:
        self._pacing.report(
            prompt=0 < received_at - self._last_send_at <= PROMPT_REPORT,
            changing=self._extra_reads_left is not None,
            after_command=self._last_was_command,
        )

    def _note_settings_timing(self, received_at: float) -> None:
        """A cook report and settings together can be pushes after a single read."""

        # Only a cook poll and a settings poll on separate idle turns can
        # retire an old missing reply. Independent pushes are not evidence
        # that the receiver has caught up.
        recovered = (
            not self.controls.changing
            and self._idle_backoff
            and self._pacing.interval == STATUS_INTERVAL
            and not (self._pacing.fallback_interval and self._pacing.busy)
            and not self._pacing.pending_cook_reads
            and self._pacing.idle_cook_at == self._last_cook_request
            and self._pacing.last_poll == 0x07
            and self._unanswered.get(0x07) == self._last_send_at
            and self._last_report_at is not None
            and self._last_send_at >= self._last_cook_request + STATUS_INTERVAL
            and received_at - self._pacing.pushed_at > CLOUD_READING_MAX_AGE
            and 0 <= self._last_report_at - self._last_cook_request < SLOW_READ_INTERVAL
            and 0 <= received_at - self._last_send_at < SLOW_READ_INTERVAL
        )
        oldest = self._pacing.reply(0x07, received_at, recovered=recovered)
        self._note_late_subscription(oldest, received_at)
        if recovered:
            self._pacing.resume()
        question = self._unanswered.get(0x0E)
        prompt = 0 < received_at - self._last_send_at <= PROMPT_REPORT
        paired = (
            prompt
            and self._last_report_at is not None
            and self._last_report_at > self._last_send_at
        )
        unsolicited = self._extra_reads_left is not None and 0x07 not in self._unanswered
        ambiguous = paired and (self._pacing.paired_push or self._last_send_at == question)
        # A settings report after a cook read can also be an older
        # answer. Paired pushes below still take priority and stop reads.
        if unsolicited and prompt and question is not None and question < self._last_send_at:
            self._pacing.interleaved_answer = True
        if unsolicited and (
            not self._answers_promptly
            or (question is not None and prompt and (self._startup_samples_only or ambiguous))
        ):
            self._pacing.congested = True
            self._extra_read_at = math.inf
        if paired:
            self._pacing.paired_push = True
        self._note_answer(0x07, received_at)

    def _note_idle_cook(self, received_at: float, asked_at: float | None) -> None:
        """Measure idle cook polls on a socket with no supporting replies."""
        pacing = self._pacing
        if (
            asked_at is None
            or self.controls.changing
            or self._answer_delays
            or pacing.busy
            or pacing.idle_cook_at != asked_at
            or self._last_send_at != max(asked_at, pacing.subscribed_at)
            or received_at - pacing.pushed_at <= CLOUD_READING_MAX_AGE
            or received_at - self._last_send_at >= HUB_SILENCE_LIMIT - SEND_SPACING
        ):
            pacing.cook_samples.clear()
            return
        delay = received_at - self._last_send_at
        previous = self._last_report_at
        if (
            previous is not None
            and self._reporting_since is not None
            and pacing.follows_push_clock(
                previous - self._reporting_since, received_at - previous, delay
            )
        ):
            # The reports kept their own cadence when we moved the poll.
            pacing.pushed_at = received_at
            pacing.late_cook = True
            pacing.interval = 2 * STATUS_INTERVAL
            pacing.cook_samples.clear()
            return
        if (
            pacing.pending_cook_reads
            and previous is not None
            and asked_at >= previous + CLOUD_READING_MAX_AGE
            and delay <= SLOW_READ_INTERVAL
        ):
            # Try another cook poll after a missed reply without retiring
            # any queued work or treating this reading as a settings answer.
            pacing.interval = STATUS_INTERVAL
        pacing.observe_cook(delay)

    def _note_cook_timing(self, received_at: float, asked_at: float | None) -> None:
        """Look for signs that reports the Hub sends by itself hide how slow it is.

        A steady round trip, even a long one, need not slow normal confirmation. If a report
        takes long and disagrees with the latest awaited answer, a push may have hidden a slow read.
        """

        if (
            self._pacing.checking_recovery
            and not self._pacing.paired_push
            and asked_at is not None
            and received_at - asked_at <= PROMPT_REPORT
            and self._pacing.last_poll == 0x05
            and self._answers_promptly
        ):
            self._pacing.resume()
        if self._pacing.pending_cook_reads:
            self._pacing.pending_cook_reads -= 1
        else:
            # A push during a change can still mask a queued read on
            # the first idle turn following that change.
            self._pacing.pushed_at = received_at
        if asked_at is not None and not self.controls.changing:
            self._try_shorter_turn(0x05, asked_at, received_at)
            if self._pacing.measuring:
                self._pacing.measuring = False
                # After a missed cook reply, a timely isolated poll can
                # restore normal spacing. Keep sharing turns until both
                # kinds of read show that the queue has drained.
                if self._pacing.pending_cook_reads and not (
                    self._pacing.last_poll == 0x05
                    and asked_at == self._last_send_at
                    and 0x07 not in self._unanswered
                    and received_at - asked_at < SLOW_READ_INTERVAL
                    and received_at - self._pacing.pushed_at > CLOUD_READING_MAX_AGE
                ):
                    # The retry cannot tell us which cook read answered.
                    # Keep the slow turn until an unambiguous poll returns.
                    self._pacing.interval = 2 * STATUS_INTERVAL
                else:
                    self._pacing.interval = min(
                        2 * STATUS_INTERVAL, max(STATUS_INTERVAL, received_at - asked_at)
                    )
            start = self._pacing.subscribed_at if self._reporting_since is None else asked_at
            if (
                (self._reporting_since is None or not self._answers_promptly)
                and received_at - start > SLOW_READ_INTERVAL
                and not 0 < received_at - self._last_send_at <= PROMPT_REPORT
            ):
                self._pacing.late_cook = True
                if self._reporting_since is None:
                    self._pacing.interval = min(
                        2 * STATUS_INTERVAL, max(STATUS_INTERVAL, received_at - start)
                    )
        self._note_idle_cook(received_at, asked_at)
        if self._extra_reads_left is None:
            return
        if asked_at is None:
            self._pushed_reports += 1
            if received_at - self._last_send_at > PROMPT_REPORT:
                # A burst can contain several snapshots from one push.
                self._first_independent_at = min(self._first_independent_at, received_at)
                if received_at - self._first_independent_at >= SEND_SPACING:
                    self._extra_read_at = math.inf
        elif self._answer_delays:
            delay, answer_delay = received_at - asked_at, self._answer_delays[-1]
            # A quick capability answer does not imply that the Hub can
            # service cook reads at the same rate. Stop following a burst
            # when later cook replies contradict that timing.
            if delay > LATE_ANSWER or (
                PROMPT_REPORT < delay
                and (not self._hub_behind or max(delay, answer_delay) > PLAN_READ_INTERVAL)
                and abs(delay - answer_delay) > PROMPT_REPORT
            ):
                # Do not let the next push immediately restart extra
                # reads if an idle poll overlapped this same check.
                if (
                    self._pacing.idle_cook_at == asked_at
                    and 0x0E in self._unanswered
                    and 0 < self._first_asked_at - asked_at <= EXTRA_READ_INTERVAL
                ):
                    self._pacing.congested = True
                self._uneven_replies = True
                self._hub_behind = False
                self._extra_read_at = math.inf

    def _check_needs_space(self, question: float) -> bool:
        """Reserve space for polls that could still be queued ahead of a check."""

        already_added = self._extra_reads_left != MAX_EXTRA_READS
        if self._startup_samples_only and already_added:
            return True
        if question != self._first_asked_at:
            return False
        if self._overlapping_poll or (
            self._pushed_reports <= 1
            and question - self._unanswered.get(0x07, -math.inf) <= EXTRA_READ_INTERVAL
        ):
            return True
        # A periodic push can happen to follow both the question and
        # one extra cook read. Do not accelerate on that evidence alone.
        return (
            already_added and not self._pacing.interleaved_answer and 0x05 not in self._unanswered
        )

    def _plan_extra_read(self, received_at: float) -> None:
        """Ask again soon if the Hub is behind and just reacted to our last message."""

        if (
            self._pacing.congested
            or not self._extra_reads_left
            or not self._answers_promptly
            or not 0 < received_at - self._last_send_at <= PROMPT_REPORT
        ):
            return
        question = self._unanswered.get(0x0E)
        if question is not None and self._check_needs_space(question):
            return
        if question is not None or self._hub_behind:
            self._extra_read_at = max(
                self._pacing.read_at,
                self._last_send_at + EXTRA_READ_INTERVAL,
                self._unanswered.get(0x0E, -math.inf) + SLOW_READ_INTERVAL,
            )
            # A settings or capability report need not return from the receive loop.
            self._end_receive_window(by=self._extra_read_at)

    async def async_takes_requests(self) -> bool:
        """Whether the hub answers a question asked now.

        A hub can go on sending its own reports while nothing sent to it arrives. Those
        reports look like answers, so ask for its capabilities, which it does not report by
        itself. A device that has never answered this question, or no longer does, can't be
        judged by it.
        """

        # A previous change cannot establish that the Hub is behind now.
        self._hub_behind = self._uneven_replies = False
        self._last_cook_request = -math.inf
        if not self._known_to_answer:
            return True
        connection = self._connection
        if connection is None:
            raise WeberCloudSocketError("The Hub is not connected.")
        try:
            return await self._async_wait_for_answer(connection)
        finally:
            self._check_sent = False

    async def _async_wait_for_answer(self, connection: ClientConnection) -> bool:
        """Measure only checks actually sent by this change on this connection."""
        self._pacing.paired_push = False
        self._request_answered.clear()
        repeat = False
        with suppress(TimeoutError):
            async with asyncio.timeout(REQUEST_CHECK_TIMEOUT):
                if self._extra_reads_left is not None and self._idle_backoff:
                    self._pacing.start_check(
                        self._first_asked_at, prompt_history=self._answers_promptly
                    )
                while not self._request_answered.is_set():
                    if self._extra_reads_left is not None:
                        turn = self._pacing.send_at if repeat else self._pacing.read_at
                        if turn > asyncio.get_running_loop().time():
                            if repeat:
                                with suppress(TimeoutError):
                                    async with asyncio.timeout_at(turn):
                                        await self._request_answered.wait()
                                    break
                            else:
                                await asyncio.sleep(turn - asyncio.get_running_loop().time())
                    # An earlier question may be lost, so don't wait for its answer first.
                    await self._async_write(
                        connection,
                        0x0E,
                        b"",
                        self.message_version,
                        repeat_question=repeat,
                    )
                    if not repeat:
                        self._first_asked_at = self._last_send_at
                        self._check_sent = True
                        # Coalesce an imminent idle poll with this check. A later
                        # regular poll can still bring out a held reply.
                        if (
                            self._extra_reads_left is not None
                            and self._cook_activity_at + STATUS_INTERVAL
                            <= self._last_send_at + EXTRA_READ_INTERVAL
                        ):
                            self._cook_activity_at = max(self._cook_activity_at, self._last_send_at)
                    repeat = True
                    # Leave room for a pending settings poll or a slow receiver.
                    # The outer request deadline and grill checks stay unchanged.
                    retry_after = ANSWER_TIMEOUT
                    settings_age = self._last_send_at - self._unanswered.get(0x07, -math.inf)
                    if (
                        self._extra_reads_left is not None
                        and self._answer_delays
                        and (self._slow_receiver or settings_age < ANSWER_TIMEOUT)
                    ):
                        retry_after = ANSWER_MATCH_WINDOW
                    with suppress(TimeoutError):
                        async with asyncio.timeout(retry_after):
                            await self._request_answered.wait()
        if self._connection is not connection:
            raise WeberCloudSocketError("The connection closed before the Hub answered.")
        # A reply during a reservation cannot stand in for an unsent question.
        answered = repeat and self._request_answered.is_set()
        if not answered:
            if (
                self._extra_reads_left is not None
                and self._startup_samples_only
                and self._pushed_reports
            ):
                self._pacing.late_cook = True
                self._pacing.checking_recovery = (
                    self._last_report_at is None
                    or self._last_report_at < self._unanswered.get(0x0E, -math.inf)
                )
                self._pacing.interval = 2 * STATUS_INTERVAL
            if (
                self._extra_reads_left is not None
                and 0 < self._first_asked_at - self._pacing.idle_cook_at <= EXTRA_READ_INTERVAL
                and not self._startup_samples_only
            ):
                self._pacing.missed_check()
            self._answers_needed = ANSWERS_NEEDED
        return answered

    def _receive_answer(self, oldest: float | None = None) -> bool:
        """Count capabilities as an answer only soon after Home Assistant asked for them.

        A hub's answers to the Weber app arrive here too, and no reply names its request. One
        that comes just after our own question can still be mistaken for the answer to it.
        """

        now = asyncio.get_running_loop().time()
        asked_at = self._unanswered.get(0x0E)
        if asked_at is None or now - asked_at > ANSWER_MATCH_WINDOW:
            return False
        # A background reply still counts toward capability support. It has
        # no check latency and cannot restart this change's read budget.
        remaining = self._extra_reads_left if self._check_sent else None
        if remaining is not None:
            if oldest is not None and not self._request_answered.is_set():
                self._pacing.answered(
                    now,
                    oldest,
                    first=self._first_asked_at,
                    last=self._last_send_at,
                    after_question=self._last_send_at == asked_at,
                    startup=self._startup_samples_only,
                    pushes=self._pushed_reports,
                    extra_reads=MAX_EXTRA_READS - remaining,
                )
            # A late answer after another send can leave work queued across
            # command steps. Pace the reads without changing the check deadline.
            if remaining < MAX_EXTRA_READS and now - self._last_send_at > PROMPT_REPORT:
                self._pacing.congested = True
            self._pacing.draining = (
                now - self._first_asked_at >= ANSWER_TIMEOUT
                and now - self._last_send_at > PROMPT_REPORT
                and (self._pacing.congested or self._startup_samples_only)
            )
            if self._pacing.draining:
                self._pacing.checking_recovery = True
                self._pacing.interval = min(2 * STATUS_INTERVAL, now - self._first_asked_at)
                self._pacing.congested = True
            elif (
                self._last_send_at == self._first_asked_at
                and not self._pushed_reports
                and now - asked_at > PROMPT_REPORT
            ):
                self._pacing.congested = False
        self._note_answer(0x0E, now)
        self._request_answered.set()
        if remaining is not None:
            # A slow Hub can also answer after a later message, but not promptly after it.
            self._hub_behind = 0 < now - self._last_send_at <= PROMPT_REPORT and (
                self._last_send_at > self._first_asked_at
            )
            self._extra_read_at = math.inf
            self._start_read_wait()
        self._answers_needed = max(0, self._answers_needed - 1)
        if self._answers_needed:
            # Ask again soon. The app rarely asks twice in so short a time.
            self._capabilities_due_at = now + CAPABILITIES_RETRY
        else:
            self._set_known_to_answer(True)
        return True

    def _forget_questions(self) -> None:
        """Forget open questions. A forgotten one was not answered, so the count starts again."""

        if 0x0E in self._unanswered:
            self._answers_needed = ANSWERS_NEEDED
        self._unanswered.clear()
        self._first_asked_at = -math.inf
        self._check_sent = False
        self._extra_read_at = math.inf
        self._extra_reads_left = None
        self._answer_delays.clear()
        self._pacing = ReadPacing(STATUS_INTERVAL)
        self._hub_behind = self._uneven_replies = False
        self._last_send_at = -math.inf
        self._last_was_command = False

    def _set_known_to_answer(self, answers: bool) -> None:
        self._reported_unanswered = 0.0
        if answers is not self._known_to_answer:
            self._known_to_answer = answers
            if self.answer_callback is not None:
                self.answer_callback(answers)

    def _count_unanswered(self, received_at: float) -> None:
        """Stop expecting answers from a device that has long reported without any.

        Otherwise one that stops answering for good, such as after a firmware update,
        would have its changes refused forever. A single answer does not restart the
        hour, because it can be meant for the app. Two in a row do, and restore the check.
        """

        if (
            self._known_to_answer
            and self._answers_needed
            and self._last_report_at is not None
            and self.controls.access is not ControlAccess.READ_ONLY
        ):
            # Time without reports, such as while the device is off, proves nothing.
            self._reported_unanswered += min(
                received_at - self._last_report_at, 2 * STATUS_INTERVAL
            )
            if self._reported_unanswered >= ANSWER_MEMORY:
                self._answers_needed = ANSWERS_NEEDED
                self._set_known_to_answer(False)

    async def _async_read_open_socket(self, type_value: int) -> None:
        now = asyncio.get_running_loop().time()
        asked_at = self._unanswered.get(type_value)
        waiting = self._extra_reads_left is not None
        # Match the event loop's absolute deadlines. Subtracting two
        # clock values can make an on-time retry look slightly early.
        if (
            waiting
            and type_value == 0x05
            and self._pacing.draining
            and now < self._last_send_at + ANSWER_MATCH_WINDOW
        ):
            return
        if waiting and now < self._pacing.read_at:
            if type_value == 0x07:
                # Keep the first free turn for the settings read. A cook
                # poll taking it instead can exhaust the confirmation window.
                self._pacing.settings_waiting = True
                self._end_receive_window(by=self._pacing.read_at)
            return
        if waiting and type_value == 0x05 and asked_at is None:
            # If the reply left other reads queued, give independent reports
            # a turn before adding to them. Only a new report can permit a change.
            if (
                self._pacing.work_pending
                and self._last_send_at == self._first_asked_at
                and self._last_report_at is not None
                and self._last_report_at > self._first_asked_at
                and now < self._last_send_at + ANSWER_TIMEOUT
            ):
                return
            # A report that came by itself doesn't show that a slow Hub is ready for more.
            if (
                self._pushed_reports
                and (self._pushed_reports > 1 or self._uneven_replies or self._slow_receiver)
                and not self._hub_behind
                and now < self._cook_activity_at + SLOW_READ_INTERVAL
            ):
                return
            if (
                (self._slow_receiver or self._uneven_replies)
                and now < self._last_send_at + ANSWER_TIMEOUT
                and (self._pushed_reports or self._last_send_at > self._first_asked_at)
            ):
                return
            if now < self._last_cook_request + self._cook_read_interval:
                return
        if asked_at is not None and now < asked_at + ANSWER_TIMEOUT:
            return
        connection = self._connection
        if connection is None:
            raise WeberCloudSocketError("The Hub is not connected.")
        if type_value == 0x07:
            self._pacing.settings_waiting = False
        # A grill precheck has no time to spare: its evidence soon grows old.
        await self._async_write(connection, type_value, b"", self.message_version, spaced=waiting)

    async def async_reserve_command(self) -> None:
        """Reserve command space before the caller checks its final evidence."""

        wait = self._pacing.send_at - asyncio.get_running_loop().time()
        if wait > 0:
            await asyncio.sleep(wait)
        await self.async_space_sends()

    async def async_space_sends(self) -> None:
        """Keep the minimum gap without blocking the receive loop for a whole turn."""
        loop = asyncio.get_running_loop()
        while (wait := self._last_send_at + self.send_spacing - loop.time()) > 0:
            await asyncio.sleep(wait)

    async def _async_write(
        self,
        connection: ClientConnection,
        type_value: int,
        payload: bytes,
        message_version: int,
        *,
        command: CookCommand | None = None,
        repeat_question: bool = False,
        spaced: bool = True,
    ) -> int:
        # A command must follow the report that allows it, so its caller waits before that.
        if command is None and spaced:
            await self.async_space_sends()
            if connection is not self._connection:
                raise WeberCloudSocketError("The connection closed before this read was sent.")
        sequence = self._next_sequence()
        frame = encode_routed_message(
            self.cloud_client.config.device_id,
            self.appliance_id,
            sequence,
            type_value,
            payload,
            message_version=message_version,
        )
        if command is not None:
            if connection is not self._connection or not self.cook_commands_ready:
                raise CommandNotSentError("The Hub is not connected.")
            self.controls.authorize_send(command)
        elif type_value == 0x0E and not repeat_question and self._extra_reads_left is not None:
            # A reply received during pacing preceded this check's first send.
            # Retries, in contrast, still want the answer to the first question.
            self._request_answered.clear()
        self._extra_read_at = math.inf
        self._first_independent_at = math.inf
        self._last_send_at = asyncio.get_running_loop().time()
        try:
            await connection.send(frame)
        except Exception:
            self.last_failure_phase = "send"
            raise
        self.sent_requests += 1
        now = self._last_send_at = asyncio.get_running_loop().time()
        # A retry can finish writing just past the answer window. Only a
        # separate unanswered question breaks a run of successful checks.
        if (
            type_value == 0x0E
            and not repeat_question
            and now - self._unanswered.get(type_value, now) > ANSWER_MATCH_WINDOW
        ):
            self._answers_needed = ANSWERS_NEEDED
        self._pacing.received_at_send = self.received_messages
        self._last_was_command = command is not None
        self._pacing.sent(type_value, now, new_check=type_value == 0x0E and not repeat_question)
        if type_value == 0x05 and type_value in self._unanswered:
            # Never carry a run of timely replies across a missed poll.
            self._pacing.cook_samples.clear()
        self._unanswered[type_value] = now
        if type_value == 0x05:
            # The poll and its retry can both answer. A lost read must
            # not conceal pushes indefinitely.
            if not self.controls.changing:
                # At the retry boundary, an old answer can arrive in the
                # same tick as this send. Reserve the next turn now.
                if (
                    self._reporting_since is not None
                    and not self._idle_backoff
                    and self._pacing.pending_cook_reads
                    and self._slow_receiver
                ):
                    self._pacing.late_cook = True
                    self._pacing.last_poll = 0x05
                self._pacing.idle_cook_at = now
            self._pacing.pending_cook_reads = min(2, self._pacing.pending_cook_reads + 1)
            self._cook_activity_at = self._last_cook_request = now
        return sequence

    async def _async_subscribe(self) -> None:
        """Initialize telemetry using only capability and current-status reads."""

        self._reads_rejected = False
        for type_value in SUBSCRIPTION_READS:
            await self._async_send(type_value, message_version=self.message_version)
        if self._pacing.subscribed_at == -math.inf:
            self._pacing.subscribed_at = self._last_send_at
        self._subscribed = True

    @property
    def _startup_reads_pending(self) -> bool:
        """Neither the initial cook read nor its retry has answered."""
        return (
            self._reporting_since is None
            and self._pacing.pending_cook_reads > 1
            and (not self._answers_promptly or self._slow_receiver)
        )

    @property
    def _idle_backoff(self) -> bool:
        return (
            self._pacing.late_cook
            or self._pacing.late_answer
            or self._pacing.busy
            or self._pacing.draining
            or (self._reporting_since is None and not self._answer_delays)
            or self._startup_reads_pending
            or self._pacing.interval > STATUS_INTERVAL
            or (self._slow_receiver and self._pacing.last_poll == 0x05)
        )

    @property
    def _next_shared_poll(self) -> float:
        turn = self._last_send_at + self._pacing.interval
        # The subscription plus one retry can fill the receiver. Leave
        # one burst of spacing for the first reply before a fifth send.
        # Without any progress after that, use one full slow turn per read.
        if (
            self._reporting_since is None
            and not self._answer_delays
            and self._pacing.subscribed_at
            < self._last_send_at
            < self._pacing.subscribed_at + 2 * STATUS_INTERVAL
        ):
            turn += len(SUBSCRIPTION_READS) * self.send_spacing
        if (
            self._startup_reads_pending
            and self._last_send_at >= self._pacing.subscribed_at + 2 * STATUS_INTERVAL
        ):
            turn = self._last_send_at + 2 * STATUS_INTERVAL
        return max(turn, self._pacing.send_at)

    @property
    def _only_cook_replies(self) -> bool:
        """This socket has answered idle cook polls but no auxiliary read."""
        return (
            not self._answer_delays
            and not self.controls.changing
            and bool(self._pacing.cook_samples)
            and 0x05 not in self._unanswered
            and (
                not self._pacing.pending_cook_reads or self._last_report_at != self._reporting_since
            )
            and self._pacing.idle_cook_at == self._last_cook_request
            and not self._pacing.busy
        )

    def _pace_overdue_settings(self, now: float, capabilities_due: bool) -> None:
        """Protect an outstanding settings read before a retry resets its age."""

        # The last reading can survive a reconnect until it expires. Only
        # reports on this socket say anything about its subscription replies.
        if (
            self._reporting_since is None
            or self._last_report_at is None
            or now < self._unanswered.get(0x07, now) + STATUS_INTERVAL
            or (self._only_cook_replies and self._pacing.consistent_cook)
        ):
            return
        # A quick cook report on subscription may be an unrelated push.
        # Keep one turn for the first retry without inferring a slow link.
        startup = not self._answer_delays
        prompt = self._last_report_at - self._last_send_at <= PROMPT_REPORT
        if startup and now - self._pacing.subscribed_at < 2 * STATUS_INTERVAL:
            if prompt and not self._idle_backoff:
                self._pacing.late_cook = True
                return
            if not self._known_to_answer and not capabilities_due:
                # Don't stack a cook poll on the settings retry. An
                # explicit wake still asks for its already due cook read.
                if now < self._cook_activity_at + STATUS_INTERVAL:
                    self._cook_activity_at = now
                return
        # If both subscription reads still appear outstanding, the next
        # turn must leave room for whatever the receiver is finishing.
        if (
            (startup and self._pacing.interval == STATUS_INTERVAL and 0x05 in self._unanswered)
            or now - self._pacing.pushed_at <= CLOUD_READING_MAX_AGE
            or (
                startup
                and not prompt
                and (not self._idle_backoff or self._reporting_since != self._last_report_at)
            )
        ):
            self._pacing.late_cook = True
            self._pacing.interval = 2 * STATUS_INTERVAL

    async def _async_probe_read_version(self) -> bool:
        """Try one read after silence. A late cook report can cancel the switch."""

        pacing = self._pacing
        if pacing.tried_alternate and pacing.last_poll == 0x07 and self._reporting_since is None:
            # Test this version with a cook read before leaving it again.
            pacing.last_poll = 0x05
        else:
            self._use_alternate_version()
            if self._subscribed:
                return False
            self.subscription_renewals += 1
            # Try cook first. If neither version answers, give each version
            # one settings turn and one cook turn without another burst.
            pacing.last_poll = 0x07 if pacing.tried_alternate else 0x05
            pacing.tried_alternate = True
        await self._async_send(pacing.last_poll, message_version=self.message_version)
        self._subscribed = True
        return True

    async def _async_send_status_read(self) -> None:
        """Use one idle turn, including when trying another read version."""

        now = asyncio.get_running_loop().time()
        if (
            self._subscribed
            and self._reporting_since is None
            and self._idle_backoff
            and now < self._next_shared_poll
        ):
            # A manual wake cannot free space in an unanswered subscription.
            return
        retry = self._pacing.retry_version == self.message_version
        self._pacing.retry_version = None
        if not self._subscribed:
            # An explicit protocol rejection is different from a quiet socket.
            self.subscription_renewals += 1
            await self._async_subscribe()
            return
        self._reads_rejected = False
        if retry and await self._async_probe_read_version():
            return
        # A missed cook poll may be the first sign of a sudden slowdown.
        # Reserve one turn for all reads before a retry can erase its age.
        if (
            not self._idle_backoff
            and self._reporting_since is not None
            and self._answers_promptly
            and not self._startup_samples_only
            and self.received_messages == self._pacing.received_at_send
            and now - self._unanswered.get(0x05, now) > SLOW_READ_INTERVAL
        ):
            self._pacing.late_cook = True
            self._pacing.measuring = True
            # Follow a missed cook poll with a different read. Retrying
            # it first could make a late cook reply look prompt.
            if 0x07 in self._unanswered:
                # Both polls are already in flight.
                self._pacing.interval = 2 * STATUS_INTERVAL
            else:
                self._pacing.last_poll = 0x05
        if (
            self._only_cook_replies
            and self._pacing.timely_cook
            and self._cook_activity_at >= self._last_cook_request
            and now >= self._pacing.subscribed_at + STATUS_INTERVAL
            and (
                self._last_cook_request > self._pacing.subscribed_at
                or self._cook_activity_at > self._pacing.subscribed_at + PROMPT_REPORT
            )
        ):
            # Keep the cook clock independent of unanswered settings. Let the
            # next cook poll take this turn unless a push covers it first.
            if self._idle_backoff:
                self._pacing.last_poll = 0x05
                await self._async_send_cook_read()
            elif self._last_cook_request <= self._pacing.subscribed_at:
                self._cook_activity_at = self._pacing.last_poll_reply_at + self.send_spacing
            return
        capabilities_due = self._capabilities_due(now)
        self._pace_overdue_settings(now, capabilities_due)
        # Share a single send opportunity. Alternate cook and auxiliary reads,
        # rotating settings and capability requests so neither can starve.
        if self._idle_backoff:
            # A delayed pair can look prompt by coincidence. Keep the prior
            # interval available if the receiver misses a turn.
            if self._pacing.fallback_interval and self._pacing.last_poll in self._unanswered:
                self._pacing.interval = self._pacing.fallback_interval
                self._pacing.fallback_interval = 0.0
            if (
                now < self._last_send_at + self._pacing.interval
                and self._reporting_since is not None
                and not (
                    self._last_send_at
                    < self._pacing.subscribed_at + 2 * STATUS_INTERVAL
                    <= self._reporting_since
                )
                and not (self._pacing.checking_recovery and self._pacing.last_poll != 0x05)
            ):
                return
            if now < self._pacing.send_at:
                return
            # Neither outstanding poll made progress. A third send can
            # erase the only remaining evidence of their age.
            if (
                self._reporting_since is not None
                and 0x05 in self._unanswered
                and 0x07 in self._unanswered
                and self._last_send_at > self._pacing.subscribed_at
                and self.received_messages == self._pacing.received_at_send
                and now < self._last_send_at + 2 * STATUS_INTERVAL
            ):
                self._pacing.interval = 2 * STATUS_INTERVAL
                return
            if self._pacing.last_poll != 0x05 and now - self._pacing.pushed_at >= STATUS_INTERVAL:
                self._pacing.last_poll = 0x05
                if self._pacing.measuring:
                    # Neither turn answered. Keep subsequent polls slow.
                    self._pacing.interval = 2 * STATUS_INTERVAL
                await self._async_send_cook_read()
                return
            await self._async_send_auxiliary_poll()
            return
        pending_since = max(
            self._unanswered.get(0x07, -math.inf), self._unanswered.get(0x05, -math.inf)
        )
        if self._slow_receiver and now < pending_since + ANSWER_TIMEOUT:
            return
        await self._async_send(0x07, message_version=self.message_version)
        if capabilities_due:
            await self._async_poll_capabilities(now)

    def _capabilities_due(self, now: float) -> bool:
        return (
            self.controls.access is not ControlAccess.READ_ONLY
            and (
                not self.capabilities_received
                or bool(self._answers_needed)
                or 0x0E in self._unanswered
            )
            and now >= self._capabilities_due_at
        )

    async def _async_send_auxiliary_poll(self) -> None:
        """Choose one supporting read, including on a cook-only connection."""
        now = asyncio.get_running_loop().time()
        capabilities_due = self._capabilities_due(now)
        # A fresh push can cover the cook turn. Reserve at least
        # every other auxiliary turn for settings, even with several
        # probes and repeated capability requests.
        if (
            self._pacing.last_auxiliary == 0x07
            and (not capabilities_due or self._pacing.prefer_target)
            and await self._async_read_next_target(idle_turn=True)
        ):
            self._pacing.prefer_target = False
            self._pacing.last_poll = self._pacing.last_auxiliary = PROGRAM_REQUEST
            return
        if not capabilities_due or self._pacing.last_auxiliary != 0x07:
            self._pacing.last_poll = self._pacing.last_auxiliary = 0x07
            await self._async_send(0x07, message_version=self.message_version)
            return
        self._pacing.prefer_target = True
        self._pacing.last_poll = self._pacing.last_auxiliary = 0x0E
        await self._async_poll_capabilities(now)

    async def _async_poll_capabilities(self, now: float) -> None:
        # Optional controls stay missing without this answer, so keep asking.
        self._capabilities_due_at = now + self._capabilities_retry
        self._capabilities_retry = min(2 * self._capabilities_retry, MAX_CAPABILITIES_RETRY)
        await self._async_send(0x0E, message_version=self.message_version)

    async def _async_send_cook_read(self) -> None:
        await self._async_send(0x05, message_version=self.message_version)

    async def _async_receive_until(
        self, connection: ClientConnection, deadline: float
    ) -> dict[str, Any] | None:
        """Return the next cook report, or None at the deadline or on a wake."""

        # A wake can arrive while a read is being sent. Do not wait after it.
        window = asyncio.timeout_at(0.0 if self._wake.is_set() else deadline)
        self._receive_window = window
        try:
            async with window:
                return await self._async_receive_status(connection)
        except TimeoutError:
            if window.expired():
                return None
            self.last_failure_phase = "receive_status"
            raise
        except Exception:
            self.last_failure_phase = "receive_status"
            raise
        finally:
            self._receive_window = None

    def _record_silence(self) -> None:
        """Keep what arrived since the last cook report for diagnostics."""

        received, cook_statuses, malformed, duplicates = self._counts_at_report
        self.last_failure_phase = "status_window_timeout"
        self.receive_timeouts = [
            *self.receive_timeouts[-4:],
            {
                "messages_before_timeout": self.received_messages - received,
                "cook_statuses_before_timeout": self.received_cook_statuses - cook_statuses,
                "malformed_cook_statuses": self.malformed_cook_statuses - malformed,
                "duplicate_cook_statuses": self.duplicate_cook_statuses - duplicates,
                "requests_sent_total": self.sent_requests,
                "status_message_version": self.message_version,
                "message_types": list(self._receive_window_types),
                "appliance_connections": list(self._receive_window_connections),
                "socket_connections": self.socket_connections,
                "relay_at_connect": self.relay_at_connect,
                "occurred_at": datetime.now(timezone.utc).isoformat(),
            },
        ]
        # An answered capability or program read can occupy the turn
        # between cook polls. It does not renew the cook reading or
        # clear an earlier silence.
        self._hub_silent = self._hub_silent or not (
            self._receive_window_connections or self._auxiliary_answered
        )
        self._start_receive_window()

    def _start_receive_window(self) -> None:
        self._receive_window_types = []
        self._receive_window_connections = []
        self._auxiliary_answered = False
        self._counts_at_report = (
            self.received_messages,
            self.received_cook_statuses,
            self.malformed_cook_statuses,
            self.duplicate_cook_statuses,
        )

    async def _async_receive_status(self, connection: ClientConnection) -> dict[str, Any]:
        """Process incoming frames until one carries a new cook report."""

        while True:
            raw = await connection.recv()
            received_at = asyncio.get_running_loop().time()
            if not isinstance(raw, bytes):
                continue
            try:
                message = decode_routed_message(raw)
            except WeberCloudSocketError as exc:
                # One unusable frame does not make the socket unusable.
                self.ignored_messages += 1
                LOGGER.debug("Ignored a cloud message: %s", exc)
                continue
            if (
                message.source_id != self.appliance_id.lower()
                or message.target_id != self.cloud_client.config.device_id.lower()
            ):
                self.ignored_messages += 1
                LOGGER.debug("Ignored a cloud message for or from another device")
                continue
            self.received_types = [*self.received_types[-19:], message.type_value]
            self.received_messages += 1
            self.received_cook_statuses += message.type_value == 0x80
            self._receive_window_types = [*self._receive_window_types[-19:], message.type_value]
            if message.type_value == 0x87:
                # A refusal also shows that requests arrive.
                self._request_answered.set()
                read_refused = self._probe_targets.refused(time.monotonic())
                if read_refused:
                    # The read failed, but its turn was answered. Leaving
                    # it open would restore the pre-recovery poll interval.
                    sent = self._unanswered.pop(PROGRAM_REQUEST, None)
                    error = parse_error_payload(message.payload)
                    self.program_read_error = error["error_type"]
                    codes = parse_tlv(message.payload).get(0, [])
                    # A refusal has no request ID. Count it as activity
                    # only for an idle program turn with no intervening send.
                    if (
                        self._pacing.last_poll == PROGRAM_REQUEST
                        and sent == self._last_send_at
                        and not self.controls.changing
                        and len(codes) == 1
                        and len(codes[0]) == 1
                        and not error["unparsed_tail_hex"]
                    ):
                        self._pacing.reply(PROGRAM_REQUEST, received_at)
                        self._auxiliary_answered = True
                # A late report can invalidate the evidence but cannot change who asked.
                earlier_read = read_refused and (
                    self._read_for_change is None
                    or self._read_for_change is not self.controls.starting_plan
                )
                if self.controls.receive_error(may_answer_read=earlier_read) or read_refused:
                    # Whoever sent the command was told. If a status read was refused
                    # instead of the target read, the next one is refused too.
                    continue
                reason = parse_error_payload(message.payload)["error_type"]
                if reason != "UNSUPPORTED_MESSAGE_VERSION":
                    # The device can't answer now. A silent one is reported as such.
                    LOGGER.debug("The hub refused a request: %s", reason)
                    continue
                if self._reads_rejected:
                    # Each read in a round can be refused. One refusal is enough.
                    continue
                if (
                    message.message_version in SUPPORTED_PROGRAM_VERSIONS
                    and message.message_version != self.message_version
                ):
                    # The device names the version it wants in the refusal itself.
                    self._alternate_status_version = self.message_version
                    self.message_version = message.message_version
                    self._withdraw_approval()
                    await self._async_subscribe()
                    # Refusals of the reads sent before this can still arrive.
                    self._reads_rejected = True
                    continue
                self._reads_rejected = True
                # A clear refusal is an answer. Only a new version or connection asks again.
                self._capabilities_due_at = math.inf
                if self._alternate_status_version is not None:
                    self.message_version, self._alternate_status_version = (
                        self._alternate_status_version,
                        self.message_version,
                    )
                    self._withdraw_approval()
                    self._subscribed = False
                raise WeberCloudRequestRejected("The hub rejected the cloud request.")
            if message.type_value == ALERT_MESSAGE:
                self._receive_alert(message)
                continue
            if message.type_value == PROGRAM_RESPONSE:
                self._unanswered.pop(PROGRAM_REQUEST, None)
                if self._probe_targets.receive(
                    message.payload,
                    message.message_version,
                    time.monotonic(),
                ):
                    self._pacing.reply(PROGRAM_REQUEST, received_at)
                    self._auxiliary_answered = True
                    self.controls.receive_targets(self._probe_targets.refresh)
                self._publish_partial()
                self._target_read_due = True
                self._end_receive_window()
                continue
            if message.type_value == CAPABILITIES_RESPONSE:
                if (
                    self._pacing.ambiguous_start
                    and self._last_report_at == self._reporting_since
                    and self._startup_samples_only
                    and 0 < received_at - self._last_send_at <= PROMPT_REPORT
                    and self._reporting_since is not None
                    and self._last_send_at > self._reporting_since
                ):
                    self._pacing.late_cook = self._pacing.ambiguous_start = False
                    self._pacing.interval = STATUS_INTERVAL
                # Damaged responses supply no pacing evidence.
                self.capabilities_received = -1 not in parse_tlv(message.payload)
                oldest = None
                if self.capabilities_received:
                    self._note_prompt_report(received_at)
                    oldest = self._pacing.reply(0x0E, received_at)
                    self._note_late_subscription(oldest, received_at)
                    self._observe_idle_turn(
                        oldest if oldest is not None else received_at, received_at
                    )
                    if (
                        self._request_answered.is_set()
                        and self._extra_reads_left is not None
                        and 0 < received_at - self._last_send_at <= PROMPT_REPORT
                        and self._answers_promptly
                    ):
                        self._pacing.followup_answer()
                answered = self._receive_answer(oldest)
                if self.capabilities_received:
                    self._auxiliary_answered |= answered
                    self._plan_extra_read(received_at)
                limits = parse_probe_limits(message.payload)
                if all(item.minimum_dc < item.maximum_dc for item in limits):
                    # A clear answer without limits ends an unclear one and keeps the last range.
                    limits = self._known_probe_limits = limits or self._known_probe_limits
                self.controls.reported_limits = limits
                self.controls.reported = parse_reported_controls(
                    message.payload, self.message_version
                )
                continue
            if message.type_value == 0x83:
                fields = parse_tlv(message.payload)
                if -1 in fields:
                    self.ignored_messages += 1
                    LOGGER.debug("Ignored a malformed appliance status")
                    continue
                self._note_prompt_report(received_at)
                self._pacing.settings_waiting = False
                self._note_settings_timing(received_at)
                self._plan_extra_read(received_at)
                appliance_status = parse_appliance_status_payload(message.payload)
                # A partial reply can omit state. An ambiguous state cannot authorize a change.
                states = fields.get(17, [])
                if states and (len(states) != 1 or len(states[0]) != 1):
                    self.controls.receive_settings({**appliance_status, "device_state": "unknown"})
                else:
                    self.controls.receive_settings(appliance_status)
                # Preserve each reply's own fields before merging partial statuses.
                connections = {}
                for name, tag in (("cloud", 4), ("wifi", 15)):
                    values = fields.get(tag, [])
                    connections[name] = (
                        "invalid"
                        if values and (len(values) != 1 or len(values[0]) != 1)
                        else appliance_status[f"{name}_connection_status"]
                    )
                self._receive_window_connections = [
                    *self._receive_window_connections[-19:],
                    connections,
                ]
                fuel_fields = fields.get(20, [])
                offline_report = appliance_status["device_state"] == "off" or (
                    appliance_status["cloud_connection_status"] == "disconnected"
                )
                if fuel_fields:
                    self.fuel_level_reports += 1
                    if len(fuel_fields) != 1 or len(fuel_fields[0]) != 1:
                        self.fuel_level_invalid_field_count += 1
                        appliance_status["fuel_level"] = None
                        self._clear_fuel_field("fuel_level")
                    else:
                        fuel_code = fuel_fields[0][0]
                        bucket = str(fuel_code) if fuel_code <= 5 else "reserved"
                        self.fuel_level_code_counts[bucket] += 1
                        # A present, one-byte code always maps to a state:
                        # known values map directly and all others to unknown.
                        fuel_level = appliance_status["fuel_level"]
                        if fuel_level == "unknown":
                            self.fuel_level_unknown_reports += 1
                        if (
                            self._last_reported_fuel_level is not None
                            and fuel_level != self._last_reported_fuel_level
                        ):
                            self.fuel_level_changes += 1
                        self._last_reported_fuel_level = fuel_level
                for key, tag in FUEL_STATUS_TAGS.items():
                    values = fields.get(tag, [])
                    value = appliance_status[key]
                    if offline_report:
                        self._clear_fuel_field(key)
                        appliance_status[key] = None
                    elif (
                        len(values) == 1
                        and len(values[0]) == 1
                        and value is not None
                        and (key != "fuel_percent" or 0 <= value <= 100)
                    ):
                        self._fuel_sample_times[key] = time.monotonic()
                        self._fuel_inherited_fields.discard(key)
                    else:
                        appliance_status[key] = None
                        if values:
                            self._clear_fuel_field(key)
                discard_stale_update_details(self._appliance_status, appliance_status)
                # Weber can send partial appliance-status frames between full
                # snapshots. Missing TLVs parse as None, but they mean "not
                # included in this frame", not that every omitted entity has
                # become unknown. Merge only reported values so one partial
                # frame cannot briefly clear all hub-level telemetry.
                self._appliance_status.update(
                    {
                        key: value
                        for key, value in appliance_status.items()
                        if key not in {"kind", "unparsed_tail_hex"} and value is not None
                    }
                )
                self._publish_partial()
                if connections["cloud"] in ("connecting", "disconnected"):
                    self._hub_away = True
                elif (self._hub_away or self._hub_silent) and connections["cloud"] == "connected":
                    # The hub is back. Ask now instead of at the next read.
                    self._hub_away = self._hub_silent = False
                    if (
                        self._pacing.late_cook
                        or self._pacing.interval > STATUS_INTERVAL
                        or self._startup_reads_pending
                    ):
                        continue
                    self.cook_only_retries += 1
                    await self._async_send(0x05, message_version=self.message_version)
                continue
            if message.type_value == 0x80:
                cook_asked_at = self._unanswered.pop(0x05, None)
                try:
                    cook_status = parse_cook_session_status_payload(message.payload, strict=True)
                except ValueError:
                    self.malformed_cook_statuses += 1
                    continue
                # A device may reuse a sequence number. Only suppress an
                # identical report carrying the same boot counter and uptime.
                clocked = (
                    cook_status.get("control_evidence_valid") is not False
                    and cook_status["boot_count"] is not None
                    and bool(cook_status["time_since_boot_raw"])
                )
                boot = cook_status["boot_count"]
                uptime = cook_status["time_since_boot_raw"]
                if (
                    clocked
                    and self._last_clocked_cook_report is not None
                    and message == self._last_clocked_cook_report
                ):
                    if (boot, uptime) == self._last_cook_clock:
                        self._late_clock = None
                    self.duplicate_cook_statuses += 1
                    continue
                previous_clock = self._last_cook_clock
                same_tick = clocked and previous_clock == (boot, uptime)
                if same_tick:
                    self._late_clock = None
                readings_only = cook_status.get("control_evidence_valid") is False
                if previous_clock is not None and not same_tick:
                    if clocked and clock_is_newer(boot, uptime, *previous_clock):
                        self._late_clock = None
                        self._clock_readings_only = False
                    else:
                        self.controls.invalidate_report()
                        self._clock_readings_only = True
                        if not clocked:
                            self._late_clock = None
                            readings_only = True
                        elif self._late_clock is None or not clock_is_newer(
                            boot, uptime, *self._late_clock
                        ):
                            self._late_clock = (boot, uptime)
                            self.ignored_messages += 1
                            continue
                        else:
                            self._late_clock = (boot, uptime)
                            readings_only = True
                # Another answer on the same tick keeps readings alive, as some clocks may be
                # coarse. For a command, the report is as old as its first copy.
                evidence_at = self._last_clock_received_at if same_tick else received_at
                readings_only |= self._clock_readings_only
                if clocked and not readings_only:
                    if previous_clock is not None and boot != previous_clock[0]:
                        self._withdraw_approval()
                        self._appliance_status.clear()
                        self._partial_cook_status = None
                        self._partial_cook_at = None
                        self._forget_questions()
                    self._last_cook_clock = (boot, uptime)
                    self._last_clock_received_at = evidence_at
                if message.message_version == self.message_version:
                    self._confirmed_status_version = self.message_version
                    self._confirmed_read_version = self.message_version
                    # Keep the legacy fallback available for controllers
                    # whose higher paired version later rejects cloud reads.
                    if message.message_version <= MESSAGE_VERSION:
                        self._alternate_status_version = None
                elif self._confirmed_status_version is not None:
                    self._withdraw_approval()
                self._expire_inherited_fuel()
                self._program_version = min(message.message_version, NEWEST_PROGRAM_VERSION)
                self._probe_targets.apply(
                    cook_status["probes"], self._program_version, cook_status["boot_count"]
                )
                self._partial_cook_status = cook_status
                self._partial_cook_at = received_at
                self.controls.receive_report(
                    cook_status, received_at=evidence_at, readings_only=readings_only
                )
                if self._recovery_started_at is not None:
                    recovery_seconds = max(0.0, received_at - self._recovery_started_at)
                    self.last_recovery_seconds = recovery_seconds
                    self.max_recovery_seconds = max(
                        self.max_recovery_seconds or 0.0, recovery_seconds
                    )
                    self._recovery_started_at = None
                self._last_clocked_cook_report = message if clocked else None
                self._note_prompt_report(received_at)
                self._note_cook_timing(received_at, cook_asked_at)
                self._plan_extra_read(received_at)
                self._cook_activity_at = received_at
                self._count_unanswered(received_at)
                self._last_report_at = received_at
                if self._reporting_since is None:
                    self._reporting_since = self._cook_activity_at
                if self._fast_recovery_pending:
                    self._fast_recovery_pending = False
                    self.fast_recoveries += 1
                self._start_receive_window()
                self._hub_silent = False
                return {
                    **cook_status,
                    **{
                        key: value for key, value in self._appliance_status.items() if key != "kind"
                    },
                }

    def _publish_partial(self) -> None:
        """Publish changes against the current cook without advancing its clock."""
        if (
            self.partial_callback is None
            or self._partial_cook_status is None
            or self._partial_cook_at is None
            or asyncio.get_running_loop().time() - self._partial_cook_at >= CLOUD_READING_MAX_AGE
        ):
            return
        status = dict(self._partial_cook_status)
        probes = [dict(probe) for probe in status["probes"]]
        self._probe_targets.refresh(probes)
        status["probes"] = probes
        status.update(
            {key: value for key, value in self._appliance_status.items() if key != "kind"}
        )
        try:
            self.partial_callback(status)
        except Exception:
            # An update that could not be published is not a socket failure.
            LOGGER.exception("Could not publish a settings or target update")

    def _receive_alert(self, message: RoutedMessage) -> None:
        """Pass on an alert the device pushed, once."""

        alert = parse_alert(message.payload, message.message_version)
        if alert is None:
            LOGGER.debug("Ignored an alert that Home Assistant doesn't use")
            return
        now = time.monotonic()
        recent = self._recent_alerts
        # The oldest come first, so stop at the first one that is still recent.
        while recent and now - next(iter(recent.values())) >= ALERT_REPEAT_SECONDS:
            recent.popitem(last=False)
        # The sender and receiver were checked. Keep a digest, not the message.
        seen = (
            message.sequence,
            message.message_version,
            hashlib.sha256(message.payload).digest(),
        )
        repeated = seen in recent
        recent[seen] = now
        recent.move_to_end(seen)
        if len(recent) > MAX_RECENT_ALERTS:
            recent.popitem(last=False)
        if not repeated and self.alert_callback is not None:
            self.alert_callback(alert)

    def _use_alternate_version(self) -> None:
        """Try the other read version until a cook report confirms one."""

        if (
            self._alternate_status_version is not None
            and self._confirmed_read_version != self.message_version
        ):
            self.message_version, self._alternate_status_version = (
                self._alternate_status_version,
                self.message_version,
            )
            self._withdraw_approval()
            self._subscribed = False

    def _withdraw_approval(self) -> None:
        """Start again without permission on this socket, and ask what is supported."""

        self._confirmed_status_version = None
        self._forget_capabilities()
        self.controls.connection_closed()

    def _forget_capabilities(self) -> None:
        """Treat every optional control as unknown until the device answers again."""

        self.capabilities_received = False
        self._capabilities_due_at = 0.0
        self._capabilities_retry = CAPABILITIES_RETRY

    def _report_failure(self, exc: Exception, error_callback: ErrorCallback) -> None:
        if self._recovery_started_at is None:
            self._recovery_started_at = time.monotonic()
        self.error_kind = (
            "credentials" if isinstance(exc, WeberCloudCredentialError) else "connection"
        )
        self.last_error_type = type(exc).__name__
        detail = str(exc) or "No response before the connection deadline"
        error_callback(f"Weber Cloud connection failed ({self.last_error_type}): {detail}")

    async def async_run(
        self,
        status_callback: StatusCallback,
        error_callback: ErrorCallback,
    ) -> None:
        """Keep one socket open and replace it only when the socket itself fails."""

        delay_index = 0
        recovered = False
        use_status_for_partials = self.partial_callback is None
        if use_status_for_partials:
            self.partial_callback = status_callback
        try:
            while not self._closed:
                # Preserve a wake request that arrives while network I/O is in
                # progress so the next attempt starts immediately.
                self._wake.clear()
                failure: Exception | None = None
                try:
                    await self._async_use_socket(status_callback, error_callback)
                except Exception as exc:
                    failure = exc
                connected = self._connection is not None
                reporting_since = self._reporting_since
                if (
                    reporting_since is not None
                    and asyncio.get_running_loop().time() - reporting_since >= STATUS_INTERVAL
                ):
                    # This socket worked, so earlier failures no longer count.
                    delay_index = 0
                    recovered = False
                await self._async_close_connection()
                if failure is None:
                    continue
                if reporting_since is not None and not recovered:
                    # Replace a working socket at once. If the new one fails
                    # before it has lasted, back off instead.
                    recovered = True
                    self._fast_recovery_pending = True
                    continue
                self._fast_recovery_pending = False
                self._report_failure(failure, error_callback)
                delay = RECONNECT_DELAYS[min(delay_index, len(RECONNECT_DELAYS) - 1)]
                delay_index += 1
                if not connected and self.error_kind != "credentials":
                    delay = min(delay, CONNECT_RETRY_LIMIT)
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=delay)
                except TimeoutError:
                    pass
        finally:
            await self.async_close()
            if use_status_for_partials:
                self.partial_callback = None

    async def _async_send_reads(self, send: Callable[[], Awaitable[object]]) -> None:
        window = asyncio.timeout(self.request_timeout)
        try:
            async with window:
                await send()
        except TimeoutError:
            if window.expired():
                self.last_failure_phase = "request_window_timeout"
            raise

    async def _async_follow_cook_poll(self, next_read: float) -> float:
        """Keep cook data fresh without treating a push as spare capacity."""
        pacing = self._pacing
        if (
            not self._only_cook_replies
            or self._last_send_at <= pacing.subscribed_at
            or self._last_report_at is None
            or self._reporting_since is None
        ):
            return next_read
        if not pacing.timely_cook:
            # A slower receiver still shares a turn between both polls.
            return self._next_shared_poll if pacing.consistent_cook else next_read
        self._cook_activity_at = pacing.cook_clock(
            reported_at=self._last_report_at,
            first_at=self._reporting_since,
            startup_spacing=len(SUBSCRIPTION_READS) * self.send_spacing,
            silence_limit=HUB_SILENCE_LIMIT,
        )
        if self._last_report_at != self._last_send_at or self._idle_backoff:
            next_read = self._cook_activity_at + STATUS_INTERVAL
        if pacing.can_add_read(len(SUBSCRIPTION_READS)):
            await self._async_send_reads(self._async_send_auxiliary_poll)
        return next_read

    async def _async_use_socket(
        self, status_callback: StatusCallback, error_callback: ErrorCallback
    ) -> None:
        """Read from one socket until it fails, needs a new token or is closed.

        A silent hub says nothing about the socket, whose own pings detect a dead
        one. Replacing it would discard reports the hub is still sending, so
        repeat the reads here and only report the interruption.
        """

        loop = asyncio.get_running_loop()
        await self._async_send_reads(self._async_subscribe)
        connection = await self._async_connect()
        self._start_receive_window()
        next_read = loop.time() + STATUS_INTERVAL
        silent_at = loop.time() + HUB_SILENCE_LIMIT
        while not self._closed:
            if self._wake.is_set():
                self._wake.clear()
                next_read = self._cook_activity_at = -math.inf
            if self.controls.changing:
                # The change asks for what it needs. A slow hub cannot answer both.
                next_read = loop.time() + STATUS_INTERVAL
            elif self._pacing.fallback_interval:
                # Recovery may have shortened a turn already in progress.
                next_read = min(next_read, self._next_shared_poll)
            # The cook and settings clocks can fall due in either order.
            # Do not let a retry erase the age of an unanswered pair.
            if (
                not self.controls.changing
                and not self._idle_backoff
                and self._reporting_since is not None
                and not self._startup_samples_only
                and 0x05 in self._unanswered
                and 0x07 in self._unanswered
                and loop.time()
                >= min(self._unanswered[0x05], self._unanswered[0x07]) + STATUS_INTERVAL
            ):
                self._pacing.late_cook = self._pacing.measuring = True
                self._pacing.interval = 2 * STATUS_INTERVAL
            if (
                not self._answer_delays
                and self._reporting_since is not None
                and not self.controls.changing
                and self._cook_activity_at != -math.inf
                and self._last_send_at > self._pacing.subscribed_at
                and self._last_send_at < self._pacing.subscribed_at + 2 * STATUS_INTERVAL
            ):
                earliest = (
                    self._pacing.subscribed_at
                    + 2 * STATUS_INTERVAL
                    + len(SUBSCRIPTION_READS) * self.send_spacing
                )
                next_read = max(next_read, earliest)
                self._cook_activity_at = max(self._cook_activity_at, earliest - STATUS_INTERVAL)
            if (
                loop.time() >= next_read
                and not self.controls.changing
                and not self._answer_delays
                and self._reporting_since is not None
                and self._pacing.waiting_for_startup(self._reporting_since, len(SUBSCRIPTION_READS))
            ):
                # Check at the due time. Even a late subscription answer
                # can release this turn without authorizing a command.
                next_read = max(next_read, self._last_send_at + 2 * STATUS_INTERVAL)
            if loop.time() >= next_read:
                if await self.hass.async_add_executor_job(self.cloud_client.token_needs_refresh):
                    # Weber bearer tokens expire after roughly 5.8 hours. Rotate
                    # the socket so a long-lived session never relies on an
                    # expired upgrade credential.
                    return
                next_read = loop.time() + STATUS_INTERVAL
                await self._async_send_reads(self._async_send_status_read)
                if self._idle_backoff:
                    next_read = self._next_shared_poll
            shared_poll = not self.controls.changing and self._idle_backoff
            # Outside a change, ask for cook reports only when one is late.
            if (
                self._extra_reads_left is not None
                and self._slow_receiver
                and (0x0E in self._unanswered or self._pushed_reports)
            ):
                self._cook_activity_at = max(self._cook_activity_at, self._last_send_at)
            # Leave room for pending settings and capability reads. Anchor
            # the deferral to a real report so retries cannot keep moving it.
            if (
                self._extra_reads_left is not None
                and (
                    self._unanswered.get(0x07) == self._last_send_at
                    or (
                        0x0E in self._unanswered
                        and (self._slow_receiver or 0x07 in self._unanswered)
                    )
                )
                and self._last_report_at is not None
            ):
                self._cook_activity_at = max(
                    self._cook_activity_at, self._last_report_at + SLOW_READ_INTERVAL
                )
            if self._extra_reads_left is not None:
                self._cook_activity_at = max(
                    self._cook_activity_at, self._pacing.read_at - STATUS_INTERVAL
                )
            if self._pacing.draining and (
                not self.controls.changing or self._extra_reads_left is not None
            ):
                self._cook_activity_at = max(
                    self._cook_activity_at,
                    self._last_send_at + ANSWER_MATCH_WINDOW - STATUS_INTERVAL,
                )
            # Give the last ordinary poll before cook data expires priority.
            settings_turn = math.inf
            if (
                self._pacing.settings_waiting
                and self._last_report_at is not None
                and loop.time() - self._last_report_at < CLOUD_READING_MAX_AGE - STATUS_INTERVAL
            ):
                settings_turn = self._pacing.read_at
            if loop.time() >= settings_turn:
                self._pacing.settings_waiting = False
                await self._async_send_reads(self.async_request_settings_report)
                continue
            if not shared_poll and loop.time() >= min(
                self._extra_read_at, self._cook_activity_at + STATUS_INTERVAL
            ):
                if self._extra_reads_left and loop.time() >= self._extra_read_at:
                    self._extra_reads_left -= 1
                await self._async_send_reads(self._async_send_cook_read)
            deadline = min(
                next_read,
                silent_at,
                settings_turn,
                math.inf if shared_poll else self._cook_activity_at + STATUS_INTERVAL,
                self._extra_read_at,
            )
            try:
                status = await self._async_receive_until(connection, deadline)
            except WeberCloudRequestRejected as exc:
                self._report_failure(exc, error_callback)
                continue
            if status is not None:
                # A first reply just after a retry could belong to the original
                # subscription. Offset the next poll to break that coincidence.
                if (
                    self._last_report_at == self._reporting_since
                    and STATUS_INTERVAL
                    <= self._last_send_at - self._pacing.subscribed_at
                    < 2 * STATUS_INTERVAL
                    and not self._pacing.late_cook
                ):
                    self._pacing.late_cook = self._pacing.ambiguous_start = True
                    next_read = loop.time() + STATUS_INTERVAL + EXTRA_READ_INTERVAL
                elif (
                    self._last_report_at == self._reporting_since
                    and not self._idle_backoff
                    and self._last_send_at - self._pacing.subscribed_at >= STATUS_INTERVAL
                ):
                    next_read = loop.time()
                silent_at = loop.time() + HUB_SILENCE_LIMIT
                self.error_kind = "connection"
                try:
                    status_callback(status)
                except Exception as exc:
                    # A report that could not be published is not a socket failure.
                    self._report_failure(exc, error_callback)
                next_read = await self._async_follow_cook_poll(next_read)
            if status is not None or self._target_read_due:
                # A target read may block on the socket. Publish first and
                # perform the read outside the receive deadline.
                self._target_read_due = False
                await self._async_send_reads(self._async_read_next_target)
            if loop.time() >= silent_at:
                self._record_silence()
                if (
                    self._last_report_at is None
                    or loop.time() - self._last_report_at >= CLOUD_READING_MAX_AGE
                ):
                    self._report_failure(TimeoutError(), error_callback)
                # Defer version selection until the next actual poll.
                self._pacing.retry_version = self.message_version
                silent_at = loop.time() + HUB_SILENCE_LIMIT

    def async_wake(self) -> None:
        """Request a read subject to receiver pacing, or retry immediately between sockets."""

        self._wake.set()
        self._end_receive_window()

    def _end_receive_window(self, *, by: float = 0.0) -> None:
        """Shorten a pending receive without delaying an earlier deadline."""

        window = self._receive_window
        if window is not None and not window.expired():
            window.reschedule(min(window.when() or 0.0, by))

    async def async_close(self) -> None:
        """Close the config-entry-owned companion socket."""

        self._closed = True
        self._wake.set()
        self._end_receive_window()
        await self._async_close_connection()
