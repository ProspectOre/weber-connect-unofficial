"""Persistent Weber companion WebSocket transport."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import ssl
import struct
import time
from collections import OrderedDict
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
from .cook_commands import (
    PLAN_COMMAND,
    SESSION_COMMAND,
    CookCommand,
    StartProbeTarget,
    encode_cook_command,
)
from .cook_controls import (
    ANSWER_TIMEOUT,
    CONFIRM_READ_INTERVAL,
    CONFIRM_TIMEOUT,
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
STATUS_INTERVAL = 10.0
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
# Lead with cook status so the first reading can arrive before the silence
# deadline even when the first five requests draw no response.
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
# Reports have no request ID. A quick one is a hint, never permission to send a command.
PROMPT_REPORT = 0.5
# Leave a slow device time to answer a capability question before adding traffic.
# Even a previously responsive device can slow down while still pushing readings.
SLOW_READ_INTERVAL = 5.0
EXTRA_READ_INTERVAL = 1.0
# Cover the simulated backlog without polling indefinitely on unsolicited reports.
MAX_EXTRA_READS = 5
# Ask again for lost capabilities after this long, doubling up to the maximum.
CAPABILITIES_RETRY = 2 * STATUS_INTERVAL
# Keep the existing minute of reduced traffic after a delayed check.
POLL_RECOVERY = 3 * CAPABILITIES_RETRY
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
        subscribe_delay: float = 0.05,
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
        self.subscribe_delay = subscribe_delay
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
        self._extra_read_at = math.inf
        self._extra_reads_left: int | None = None
        self._reply_delay = math.inf
        self._last_prompt_answer = -math.inf
        self._check_read_interval: float | None = None
        self._late_check_at = -math.inf
        self._prompt_open_retry = False
        self._first_read_at = -math.inf
        self._slow_reads_until = -math.inf
        self._late_answer_after_pushes = False
        self._background_since = -math.inf
        self._quiet_retry = False
        self._retry_idle_poll = False
        self._pushed_during_check = False
        self._pushed_reports: int
        self._reset_cook_timing()
        self._saw_late_reply = False
        self._last_cook_request = -math.inf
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
        # Identify the probe whose program was requested by the waiting change.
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

    async def _async_read_next_target(self) -> None:
        """Ask for one probe's target, unless an answer is still expected."""

        # A refusal during a change would end it, so only ask what the change needs.
        changing = self.controls.changing
        wanted = self.controls.confirming_probe
        # A pushed report must not start an idle program read beside a
        # deferred status poll. A later report can still request the target.
        if not changing and asyncio.get_running_loop().time() < self._poll_after():
            return
        if changing and wanted is None:
            return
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
            if self._quiet_retry or (
                math.isfinite(self._late_check_at) and self._reply_delay >= SLOW_READ_INTERVAL
            ):
                # A quick answer after the retry may belong to the first
                # question. Give the worker time to drain after the change.
                self._background_since = asyncio.get_running_loop().time()
                self._slow_reads_until = self._background_since + POLL_RECOVERY
                # On a polling-only link a missed cook poll can otherwise
                # leave readings stale. Allow one ordinary retry if the
                # confirmation read itself got a timely report.
                self._retry_idle_poll = (
                    self._quiet_retry
                    and self._last_report_at is not None
                    and 0 < self._last_report_at - self._last_cook_request < SLOW_READ_INTERVAL
                )
            elif SLOW_READ_INTERVAL <= self._reply_delay < math.inf:
                # A slow first answer needs no retry. Watch the next minute
                # for a genuine gap before spacing out ordinary cook reads.
                self._slow_reads_until = asyncio.get_running_loop().time()
            # A plan can only be awaiting storage during its own wait.
            self._unanswered.pop(PLAN_COMMAND, None)

    def _start_read_wait(self) -> None:
        """Give each step its own budget for extra reads."""

        # A push can hide a queued read. Keep its deadline across steps
        # after a retry with pushes, or a burst with uneven replies. A retry
        # alone must not delay the read that confirms the next command.
        masked = self._pushed_during_check and math.isinf(self._reply_delay)
        if not self._push_can_mask_read and (
            not self._uneven_replies or (not masked and self._pushed_reports < 2)
        ):
            self._last_cook_request = -math.inf
        self._pushed_reports = 0
        self._extra_reads_left = MAX_EXTRA_READS
        self._check_read_interval = None

    @property
    def _push_can_mask_read(self) -> bool:
        return self._pushed_during_check and SLOW_READ_INTERVAL <= self._reply_delay < math.inf

    def _poll_after(self) -> float:
        """Leave room for pending requests after a delayed check on a slow link."""
        if not self.controls.changing:
            # A late report may change the speed estimate without draining
            # older work. Keep the bounded idle backoff until it expires.
            return min(self._last_send_at + CAPABILITIES_RETRY, self._slow_reads_until)
        if (
            self._extra_reads_left is None  # Grill prechecks never use this backoff.
            or self._reply_delay < ANSWER_TIMEOUT
            or not math.isfinite(self._late_check_at)
        ):
            return -math.inf
        # Keep the first ordinary poll after a late answer, even if other
        # reports stop. Subsequent sends leave room for outstanding replies.
        if self._last_send_at < self._late_check_at:
            return self._late_check_at + STATUS_INTERVAL
        return self._last_send_at + ANSWER_MATCH_WINDOW

    def _reset_cook_timing(self) -> None:
        self._uneven_replies = False
        self._pushed_reports = 0
        self._prompt_cook_reads = 0

    def _note_cook_timing(self, received_at: float, asked_at: float | None) -> None:
        """Use the first report after a cook read to estimate its round trip.

        A steady round trip, even a long one, need not slow normal confirmation.
        If a report takes longer than the shortest polling interval and cook and
        settings or capability timings disagree, a push may have masked a slow read.
        """

        if self._extra_reads_left is None:
            return
        if asked_at is None:
            self._pushed_reports += 1
            if (
                self._check_read_interval is not None
                and received_at - self._last_send_at > PROMPT_REPORT
            ):
                self._uneven_replies = True
            # One unrelated push can fall between the question and the first
            # extra read. Two outside the prompt window indicate a stream
            # independent of our sends. Leave the slow receiver alone.
            if (
                self._pushed_reports > 1
                and self._last_report_at is not None
                and self._last_report_at - self._last_send_at > PROMPT_REPORT
            ):
                self._prompt_cook_reads = 0
                if self._extra_reads_left == MAX_EXTRA_READS and 0x0E in self._unanswered:
                    self._extra_read_at = math.inf
            return
        delay = received_at - asked_at
        self._prompt_cook_reads = self._prompt_cook_reads + 1 if 0 < delay <= PROMPT_REPORT else 0
        if (
            math.isfinite(self._reply_delay)
            and max(self._reply_delay, delay) > PLAN_READ_INTERVAL
            and abs(delay - self._reply_delay) > PROMPT_REPORT
        ):
            self._uneven_replies = True
            # A slow answer can arrive just after an unrelated poll. A cook
            # read with nothing written since can disprove that fast estimate.
            if asked_at == self._last_send_at and self._reply_delay <= PROMPT_REPORT:
                self._reply_delay = delay
                self._extra_read_at = math.inf

    def _pace_target_read(self, *, cook: bool) -> bool:
        """Allow two spaced reads when a retry left the link speed unknown."""
        if (
            self._read_for_change is None
            or self._read_for_change is not self.controls.starting_plan
            or self.controls.confirming_probe is None
            or not math.isinf(self._reply_delay)
        ):
            return False
        if self._extra_reads_left == MAX_EXTRA_READS - 1:
            # Only a prompt report following the first extra read can earn a second.
            return self._last_send_at == self._last_cook_request
        # A different report immediately after the program request can be
        # traffic queued ahead of its answer. Require two prompt cook reads
        # as well. A stream of pushes alone cannot establish this pattern.
        return (
            self._extra_reads_left == MAX_EXTRA_READS
            and not cook
            and self._last_send_at == self._unanswered.get(PROGRAM_REQUEST)
            and self._prompt_cook_reads >= 2
            and self._last_send_at - self._last_cook_request <= PROMPT_REPORT
        )

    def _note_report(
        self, received_at: float, *, sent_at: float | None = None, cook: bool = False
    ) -> None:
        """Pace reads from report timing, separately from command authorization.

        A settings or capability reply can suggest a fast link. A slow cook
        or program response can contradict it. A prompt cook report alone
        cannot establish that a reply is held.
        """

        elapsed = received_at - self._last_send_at
        if sent_at is not None:
            self._reply_delay = received_at - sent_at
            # The subscription sends several requests together. Only keep a
            # speed hint from a later question or settings poll.
            if (
                self._reporting_since is not None
                and sent_at > self._reporting_since
                and self._reply_delay <= PROMPT_REPORT
            ):
                self._last_prompt_answer = received_at
            self._reset_cook_timing()
            if self._reply_delay > PROMPT_REPORT:
                self._extra_read_at = math.inf
        if not self._extra_reads_left or not 0 < elapsed <= PROMPT_REPORT:
            return
        if self._reply_delay > PROMPT_REPORT and self._check_read_interval is None:
            if self._pace_target_read(cook=cook):
                self._extra_read_at = self._last_send_at + SLOW_READ_INTERVAL
                self._end_receive_window(by=self._extra_read_at)
            return
        if not cook and self._last_send_at == self._last_cook_request:
            self._saw_late_reply = True
        question = self._unanswered.get(0x0E)
        if (
            question is not None
            and self._extra_reads_left == MAX_EXTRA_READS
            and self._last_send_at != question
        ):
            # A push just after a regular poll says nothing about the question.
            return
        if question is not None or self._saw_late_reply:
            # When pacing a check, also leave the prompt-report window clear.
            # A five-second answer must not look like a reply to the extra read.
            grace = SLOW_READ_INTERVAL + (
                PROMPT_REPORT if self._check_read_interval is not None else 0
            )
            if (
                self._check_read_interval == SLOW_READ_INTERVAL
                and self._extra_reads_left < MAX_EXTRA_READS
            ):
                # One read has already gone out without a speed estimate.
                # Leave half the retry's answer window free before adding more.
                grace = ANSWER_MATCH_WINDOW / 2
            self._extra_read_at = max(
                self._last_send_at + (self._check_read_interval or EXTRA_READ_INTERVAL),
                self._unanswered.get(0x0E, -math.inf) + grace,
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

        # A fresh question always gets its own answer window. A reply still
        # queued from the previous check can affect pacing, never approval.
        loop = asyncio.get_running_loop()
        previous_late_check = self._late_check_at
        self._quiet_retry = self._retry_idle_poll = False
        self._prompt_open_retry = False
        self._late_check_at = -math.inf
        self._late_answer_after_pushes = False
        self._pushed_during_check = False
        self._saw_late_reply = False
        # Do not carry a fast sample beyond one command confirmation window.
        if loop.time() - self._last_prompt_answer > CONFIRM_TIMEOUT:
            self._last_prompt_answer = -math.inf
        self._reset_cook_timing()
        if not self._known_to_answer:
            return True
        connection = self._connection
        if connection is None:
            raise WeberCloudSocketError("The Hub is not connected.")
        # A previous fast sample is stale when the last settings poll is
        # still unanswered and no prompt cook report accompanied it.
        if (
            self._reply_delay <= PROMPT_REPORT
            and self._unanswered.get(0x07) == self._last_send_at
            and asyncio.get_running_loop().time() - self._last_send_at > PROMPT_REPORT
            and (
                self._last_report_at is None
                or not 0 <= self._last_report_at - self._last_send_at <= PROMPT_REPORT
            )
        ):
            self._reply_delay = math.inf
        self._request_answered.clear()
        started = loop.time()
        previous_delay = self._reply_delay
        attempts = 0
        with suppress(TimeoutError):
            async with asyncio.timeout(REQUEST_CHECK_TIMEOUT):
                while not self._request_answered.is_set():
                    # An earlier question may be lost, so don't wait for its answer first.
                    attempts += 1
                    await self._async_write(
                        connection, 0x0E, b"", self.message_version, repeat_question=attempts > 1
                    )
                    await self._async_wait_for_answer(repeated=attempts > 1)
        if self._connection is not connection:
            raise WeberCloudSocketError("The connection closed before the Hub answered.")
        self._slow_reads_until = -math.inf
        if attempts > 1:
            self._note_retried_check(started, previous_delay)
        elif (
            started - previous_late_check < REQUEST_CHECK_TIMEOUT
            and ANSWER_TIMEOUT <= previous_delay < math.inf
            and self._reply_delay < SLOW_READ_INTERVAL
        ):
            # One fast answer could belong to the preceding retry. Preserve
            # the old backoff without extending its original timestamp.
            self._reply_delay = previous_delay
            self._late_check_at = previous_late_check
            self._uneven_replies = True
        if not self._request_answered.is_set():
            self._answers_needed = ANSWERS_NEEDED
            # The pending receive can still be waiting for the last question.
            # Recalculate the idle cook deadline as soon as the check ends.
            self._end_receive_window()
        return self._request_answered.is_set()

    async def _async_wait_for_answer(self, *, repeated: bool) -> None:
        """Pace one attempt inside the overall request check."""

        # A quick connection can slow down with polls still ahead
        # of the question. Give them the full answer window before
        # repeating it. The overall check still ends at 25 seconds.
        queued = any(
            self._last_send_at - self._unanswered.get(kind, -math.inf) < ANSWER_MATCH_WINDOW
            for kind in (0x05, 0x07)
        )
        # The settings poll that supplied the estimate is paused
        # during a change. A missed answer can outlast that estimate.
        # Don't send alongside a queued poll or a known slow worker.
        if not queued:
            if math.isinf(self._reply_delay):
                # A missed cook read invalidates the previous fast sample.
                # At five-second spacing the first extra read cannot put a
                # second one in the queue just before the ten-second retry.
                self._check_read_interval = (
                    EXTRA_READ_INTERVAL
                    if math.isfinite(self._last_prompt_answer)
                    else SLOW_READ_INTERVAL
                )
            elif repeated and PROMPT_REPORT < self._reply_delay < SLOW_READ_INTERVAL:
                self._check_read_interval = CONFIRM_READ_INTERVAL
        retry = ANSWER_MATCH_WINDOW if queued else ANSWER_TIMEOUT
        try:
            async with asyncio.timeout(retry):
                await self._request_answered.wait()
        except TimeoutError:
            # Don't displace a paced read with a third question.
            # The second is still within its 15-second match window.
            if (
                repeated
                and self._check_read_interval in (SLOW_READ_INTERVAL, CONFIRM_READ_INTERVAL)
                and math.isfinite(self._extra_read_at)
            ):
                await self._request_answered.wait()
        finally:
            self._check_read_interval = None

    def _note_retried_check(self, started: float, previous_delay: float) -> None:
        """An answer to either attempt cannot establish a fast link by itself."""

        self._uneven_replies = True
        # On a steady slow connection an earlier poll and the first
        # question can finish one polling interval apart. A push there
        # is not enough to postpone a fresh read after a prompt retry.
        steady_slow = SLOW_READ_INTERVAL <= previous_delay < ANSWER_TIMEOUT
        self._quiet_retry = self._last_report_at is None or self._last_report_at < started
        unanswered = not self._request_answered.is_set()
        # Even a previously fast worker can stall. No cook report during
        # the check and a pending read outweigh the previous speed sample.
        pending = self._quiet_retry and (0x05 in self._unanswered or unanswered)
        if pending or (
            PROMPT_REPORT < previous_delay
            and (
                unanswered
                or self._saw_late_reply
                or (self._pushed_during_check and not steady_slow)
                or self._reply_delay > PROMPT_REPORT
            )
        ):
            self._late_check_at = asyncio.get_running_loop().time()
            self._reply_delay = self._late_check_at - started
            if math.isinf(previous_delay):
                # Without a baseline, a second answer after a command is
                # insufficient evidence to accelerate confirmation reads.
                self._saw_late_reply = False
        else:
            self._reply_delay = math.inf

    def _receive_answer(self) -> None:
        """Count capabilities as an answer only soon after Home Assistant asked for them.

        A hub's answers to the Weber app arrive here too, and no reply names its request. One
        that comes just after our own question can still be mistaken for the answer to it.
        """

        now = asyncio.get_running_loop().time()
        asked_at = self._unanswered.get(0x0E)
        # An answer after a burst of pushes can reveal a queued read even
        # when it arrives too late to count. Retain this for idle pacing
        # before the report resets the timing samples.
        if now < self._slow_reads_until and self._pushed_reports:
            self._late_answer_after_pushes = True
        if asked_at is None or now - asked_at > ANSWER_MATCH_WINDOW:
            return
        del self._unanswered[0x0E]
        self._request_answered.set()
        if self._extra_reads_left is not None:
            # A regular poll can fall between a question and its prompt answer.
            self._pushed_during_check = self._pushed_reports > 0
            self._saw_late_reply = self._last_send_at > asked_at and now - asked_at > PROMPT_REPORT
            self._extra_read_at = math.inf
            self._start_read_wait()
        self._answers_needed = max(0, self._answers_needed - 1)
        if self._answers_needed:
            # Ask again soon. The app rarely asks twice in so short a time.
            self._capabilities_due_at = now + CAPABILITIES_RETRY
        else:
            self._set_known_to_answer(True)

    def _forget_questions(self) -> None:
        """Forget open questions. A forgotten one was not answered, so the count starts again."""

        if 0x0E in self._unanswered:
            self._answers_needed = ANSWERS_NEEDED
        self._unanswered.clear()
        self._quiet_retry = self._retry_idle_poll = False
        self._prompt_open_retry = False
        self._background_since = -math.inf
        self._late_check_at = self._slow_reads_until = -math.inf
        self._extra_read_at = math.inf
        self._extra_reads_left = None
        self._reply_delay = math.inf
        self._reset_cook_timing()
        self._saw_late_reply = False
        self._last_send_at = -math.inf
        self._last_prompt_answer = -math.inf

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

    def _probe_read_busy(self, now: float) -> bool:
        """Leave room for a plan and its start on a slow or unmeasured link."""
        if self._reply_delay < SLOW_READ_INTERVAL:
            return False
        if self.controls.starting_plan is None:
            # A regular poll can still show the plan ready during the storage wait.
            return PLAN_COMMAND in self._unanswered
        # A push can mask a queued read. Let the normal poll or an incoming
        # report provide progress while a start or value request is in flight.
        return not self._prompt_cook_reads and any(
            now - self._unanswered.get(kind, -math.inf) < ANSWER_TIMEOUT
            for kind in (SESSION_COMMAND, PROGRAM_REQUEST)
        )

    async def _async_read_open_socket(self, type_value: int) -> None:
        now = asyncio.get_running_loop().time()
        asked_at = self._unanswered.get(type_value)
        if self._extra_reads_left is None:
            # A grill precheck must not inherit a previous change's timing.
            self._quiet_retry = self._retry_idle_poll = False
            self._prompt_open_retry = False
            self._saw_late_reply = False
            self._late_check_at = self._slow_reads_until = -math.inf
        elif type_value == 0x05 and (now < self._poll_after() or self._probe_read_busy(now)):
            return
        elif type_value == 0x05 and asked_at is None:
            # One intervening push must not delay a normal confirmation read.
            # On a continuous stream, avoid queuing reads faster than the Hub works.
            catching_up = self._reply_delay <= PROMPT_REPORT and self._saw_late_reply
            if self._push_can_mask_read or (
                not catching_up and (self._uneven_replies or self._pushed_reports > 1)
            ):
                asked_at = self._last_cook_request
        if asked_at is not None and now - asked_at < ANSWER_TIMEOUT:
            return
        connection = self._connection
        if connection is None:
            raise WeberCloudSocketError("The Hub is not connected.")
        await self._async_write(connection, type_value, b"", self.message_version)

    async def _async_write(
        self,
        connection: ClientConnection,
        type_value: int,
        payload: bytes,
        message_version: int,
        *,
        command: CookCommand | None = None,
        repeat_question: bool = False,
    ) -> int:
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
        self._extra_read_at = math.inf
        self._last_send_at = -math.inf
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
        if type_value == 0x05:
            if type_value in self._unanswered:
                # Replacing an unanswered status read invalidates the old
                # fast sample, even if the replacement gets a quick push.
                self._last_prompt_answer = -math.inf
                self._retry_idle_poll = False
            self._cook_activity_at = self._last_cook_request = now
        elif type_value in (0x07, 0x0E):
            self._background_since = now
            # A settings or capability poll can displace one cook reply
            # on a link that is catching up. Keep one retry after a quick read.
            if (
                not self.controls.changing
                and now < self._slow_reads_until + POLL_RECOVERY
                and self._last_report_at is not None
                and 0 < self._last_report_at - self._last_cook_request <= PROMPT_REPORT
            ):
                self._retry_idle_poll = True
        self._unanswered[type_value] = now
        return sequence

    async def _async_subscribe(self) -> None:
        """Initialize telemetry using only capability and current-status reads."""

        self._reads_rejected = False
        for type_value in SUBSCRIPTION_READS:
            await self._async_send(type_value, message_version=self.message_version)
            if self.subscribe_delay:
                await asyncio.sleep(self.subscribe_delay)
        self._subscribed = True

    def _defer_status_poll(self, now: float) -> bool:
        """Share the worker between cook reports and background reads."""
        # A delayed answer can briefly look fast. While the last readings
        # are still arriving, let outstanding work finish before restarting
        # regular settings and capability polls. Age out missing replies.
        if (
            now < self._slow_reads_until + POLL_RECOVERY
            and self._last_report_at is not None
            and now - self._last_report_at < POLL_RECOVERY
            and any(
                now - self._unanswered.get(k, -math.inf) < POLL_RECOVERY for k in SUBSCRIPTION_READS
            )
        ):
            return True
        # On a persistently slow link leave room for a background poll
        # each minute. Otherwise the cook poll can take every available turn.
        return now - self._background_since < POLL_RECOVERY and (
            now < self._poll_after()
            or (now < self._slow_reads_until and self._next_cook_read() <= now + SLOW_READ_INTERVAL)
        )

    async def _async_send_status_read(self) -> None:
        """Ask for Hub status and renew the subscription after a version change."""

        if not self._subscribed:
            self.subscription_renewals += 1
            if self._reporting_since is None or self._reads_rejected:
                await self._async_subscribe()
                return
            # Reports arrived after a silent window. Try the new version
            # at the regular pace instead of repeating three reads together.
            self._subscribed = True
        self._reads_rejected = False
        now = asyncio.get_running_loop().time()
        controls_enabled = self.controls.access is not ControlAccess.READ_ONLY
        if self._defer_status_poll(now):
            return
        # A Hub that takes five seconds per request can process only two per
        # poll. Leave room for a cook read. With controls enabled, also reserve
        # that room until we know how fast the Hub answers.
        slow = now < self._slow_reads_until + POLL_RECOVERY or (
            self._reply_delay > PROMPT_REPORT
            and (controls_enabled or math.isfinite(self._reply_delay))
        )
        ask_capabilities = (
            controls_enabled
            and (not self.capabilities_received or self._answers_needed or 0x0E in self._unanswered)
            and now >= self._capabilities_due_at
            and now - self._unanswered.get(0x0E, -math.inf) >= ANSWER_MATCH_WINDOW
        )
        if not slow or (
            not ask_capabilities
            and now - self._unanswered.get(0x07, -math.inf) >= ANSWER_MATCH_WINDOW
        ):
            await self._async_send(0x07, message_version=self.message_version)
        if ask_capabilities:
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
        now = asyncio.get_running_loop().time()
        # A worker that needs more than five seconds per request can
        # answer the first question without a retry and still fall behind.
        # Only renew backoff on fresh gaps, never throughout an outage.
        if (
            not self.controls.changing
            and self._last_report_at is not None
            and now - self._last_report_at < CLOUD_READING_MAX_AGE
            and now < self._slow_reads_until + POLL_RECOVERY
        ):
            self._slow_reads_until = now + POLL_RECOVERY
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
        # A hub that still answers status reads has not gone away.
        self._hub_silent = self._hub_silent or not self._receive_window_connections
        self._start_receive_window()

    def _start_receive_window(self) -> None:
        self._receive_window_types = []
        self._receive_window_connections = []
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
                    self.program_read_error = parse_error_payload(message.payload)["error_type"]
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
                delay = self._probe_targets.receive(
                    message.payload,
                    message.message_version,
                    time.monotonic(),
                )
                if self._read_for_change is not None and not self._probe_targets.read_pending:
                    if self._read_for_change is self.controls.starting_plan:
                        self._extra_read_at = math.inf
                    self._read_for_change = None
                # A long wait for the matching value can reveal a slow link
                # after a retry. It cannot establish that the link is fast.
                if (
                    delay is not None
                    and delay >= SLOW_READ_INTERVAL
                    and self._reply_delay > PROMPT_REPORT
                ):
                    self._reply_delay = delay
                    self._extra_read_at = math.inf
                self.controls.receive_targets(self._probe_targets.refresh)
                self._publish_partial()
                self._target_read_due = True
                self._end_receive_window()
                continue
            if message.type_value == CAPABILITIES_RESPONSE:
                # A lone intervening read may just have coincided with a slow
                # answer. Without a speed sample, time the actual question until
                # successive extra reads have each elicited a prompt report.
                question = self._unanswered.get(0x0E)
                # During recovery, time the question itself. A status read
                # just before an answer can make a slow link look fast.
                draining = (
                    received_at < self._slow_reads_until
                    and SLOW_READ_INTERVAL <= self._reply_delay < math.inf
                )
                if question is not None and (
                    (self._check_read_interval is None and not draining)
                    or (
                        self._check_read_interval == EXTRA_READ_INTERVAL
                        and self._extra_reads_left is not None
                        and self._extra_reads_left < MAX_EXTRA_READS - 1
                        and (not self._uneven_replies or self._prompt_cook_reads >= 2)
                    )
                ):
                    question = self._last_send_at
                self._receive_answer()
                # A damaged answer grants nothing, so ask again.
                self.capabilities_received = -1 not in parse_tlv(message.payload)
                if self.capabilities_received:
                    # A second answer just after our next send suggests
                    # progress. Only _receive_answer can pass a check above.
                    if (
                        question is None
                        and self._extra_reads_left
                        and self._saw_late_reply
                        and received_at - self._late_check_at < ANSWER_MATCH_WINDOW
                        and 0 < received_at - self._last_send_at <= PROMPT_REPORT
                    ):
                        question = self._last_send_at
                    self._note_report(received_at, sent_at=question)
                    if (
                        self._extra_reads_left is not None
                        and question is None
                        and 0 < received_at - self._late_check_at <= PROMPT_REPORT
                    ):
                        # Two answers close together suggest a released queue.
                        # Neither tells us how long a single question took.
                        self._last_prompt_answer = received_at
                        self._late_check_at = self._slow_reads_until = -math.inf
                        self._reply_delay = math.inf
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
                # An old settings reply just after a different send can make a
                # slow device look fast. Only time a request still last in line.
                settings_at = self._unanswered.pop(0x07, None)
                if settings_at != self._last_send_at:
                    settings_at = None
                fields = parse_tlv(message.payload)
                if -1 in fields:
                    self.ignored_messages += 1
                    LOGGER.debug("Ignored a malformed appliance status")
                    continue
                self._note_report(received_at, sent_at=settings_at)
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
                    # A delayed settings reply can look like a recovery. Don't
                    # duplicate a recent cook read while a change is waiting.
                    self._hub_away = self._hub_silent = False
                    cook_at = self._unanswered.get(0x05, -math.inf)
                    if (
                        self._extra_reads_left is None
                        and (self.controls.changing or received_at >= self._slow_reads_until)
                    ) or received_at - cook_at >= ANSWER_TIMEOUT:
                        self.cook_only_retries += 1
                        await self._async_send(0x05, message_version=self.message_version)
                continue
            if message.type_value == 0x80:
                cook_requested_at = self._unanswered.pop(0x05, None)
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
                self._note_cook_timing(received_at, cook_requested_at)
                self._note_report(received_at, cook=True)
                self._cook_activity_at = received_at
                self._count_unanswered(received_at)
                self._last_report_at = received_at
                if self._reporting_since is None:
                    self._reporting_since = self._cook_activity_at
                    # The first report can be a late answer to the original
                    # poll, even if it follows the retry almost immediately.
                    opening_delay = received_at - self._first_read_at
                    if (
                        not self.controls.changing
                        and cook_requested_at is not None
                        and SLOW_READ_INTERVAL + PROMPT_REPORT < opening_delay < CAPABILITIES_RETRY
                    ):
                        self._prompt_open_retry = (
                            0 < received_at - cook_requested_at <= PROMPT_REPORT
                        )
                        self._background_since = received_at
                        self._slow_reads_until = received_at + POLL_RECOVERY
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

    async def _async_send_reads(self, send: Callable[[], Awaitable[None]]) -> None:
        window = asyncio.timeout(self.request_timeout)
        try:
            async with window:
                await send()
        except TimeoutError:
            if window.expired():
                self.last_failure_phase = "request_window_timeout"
            raise

    def _next_cook_read(self) -> float:
        """Avoid polling alongside a pending question or its retry."""
        due = self._cook_activity_at + STATUS_INTERVAL
        if self._extra_reads_left is not None and (
            self._check_read_interval is None or self._pushed_reports > 1
        ):
            # Leave time for a prompt answer before the silence limit.
            question = self._unanswered.get(0x0E, -math.inf)
            latest = self._cook_activity_at + HUB_SILENCE_LIMIT - PROMPT_REPORT
            due = max(due, min(question + ANSWER_MATCH_WINDOW, latest))
        after = self._poll_after()
        if not self.controls.changing:
            due, after = self._idle_cook_read(due, after)
        return max(after, min(due, self._extra_read_at))

    def _idle_cook_read(self, due: float, after: float) -> tuple[float, float]:
        """Give cook reads priority without queuing them on a busy worker."""
        report = self._last_report_at
        recovering = report is not None and report < self._slow_reads_until
        if report is not None and recovering:
            delay = report - self._last_cook_request
            if self._reporting_since == report and 0 < delay <= PROMPT_REPORT:
                # The initial poll was repeated and a report arrived just
                # afterwards. Allow one spaced read to move the queue along.
                due = self._last_cook_request + SLOW_READ_INTERVAL + PROMPT_REPORT
            elif SLOW_READ_INTERVAL < delay < STATUS_INTERVAL:
                # Ten seconds from a late report would leave less than
                # the observed round trip before the next silence deadline.
                due = self._last_cook_request + HUB_SILENCE_LIMIT
        if 0x05 in self._unanswered:
            if report is not None:
                since_report = self._last_cook_request - report
                # Once the first report arrives, only a prompt answer to
                # another read can justify normal polling during startup.
                opening = (
                    recovering
                    and report == self._reporting_since
                    and self._prompt_open_retry
                    and since_report < CAPABILITIES_RETRY
                    and 0 < self._reply_delay <= PROMPT_REPORT
                )
                if opening or (
                    self._retry_idle_poll and STATUS_INTERVAL <= since_report < HUB_SILENCE_LIMIT
                ):
                    after = -math.inf
            return due, after
        # If a background poll got a turn during sustained recovery,
        # don't issue a cook read alongside it before it can answer.
        if (
            self._last_send_at == self._background_since
            and self._late_check_at < self._background_since < self._slow_reads_until
            and self._background_since in (self._unanswered.get(0x07), self._unanswered.get(0x0E))
        ):
            return due, after
        # A Hub that only answers reads needs its ordinary ten-second poll.
        # A closely spaced pair of writes or pushes alongside a late
        # answer can hide a queued read. Allow that read its usual answer
        # window, always leaving time for a reply before the silence limit.
        paired = 0 < self._last_send_at - self._last_cook_request <= CONFIRM_READ_INTERVAL
        late = self._late_answer_after_pushes or (
            self._push_can_mask_read and self._reply_delay >= ANSWER_MATCH_WINDOW
        )
        if paired or late:
            return due, min(
                after,
                self._last_cook_request + ANSWER_MATCH_WINDOW,
                self._cook_activity_at + HUB_SILENCE_LIMIT - PROMPT_REPORT,
            )
        return due, -math.inf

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
        self._first_read_at = self._last_cook_request
        connection = await self._async_connect()
        self._start_receive_window()
        # Let the Hub answer before retrying. Align the first poll with the
        # initial cook read so it cannot add another one just before the retry.
        first_poll = True
        next_read = self._cook_activity_at + STATUS_INTERVAL
        silent_at = loop.time() + HUB_SILENCE_LIMIT
        while not self._closed:
            if self._wake.is_set():
                self._wake.clear()
                first_poll = False
                next_read = self._cook_activity_at = loop.time() - STATUS_INTERVAL
            if self.controls.changing:
                # The change asks for what it needs. A slow hub cannot answer both.
                next_read = loop.time() + STATUS_INTERVAL
            if loop.time() >= next_read:
                if await self.hass.async_add_executor_job(self.cloud_client.token_needs_refresh):
                    # Weber bearer tokens expire after roughly 5.8 hours. Rotate
                    # the socket so a long-lived session never relies on an
                    # expired upgrade credential.
                    return
                next_read = loop.time() + STATUS_INTERVAL
                # The three initial reads can fill a slow inbox. With no
                # answer at all, let the cook poll below retry on its own.
                if not (
                    first_poll
                    and not self._reads_rejected
                    and self._reporting_since is None
                    and all(kind in self._unanswered for kind in SUBSCRIPTION_READS)
                ):
                    await self._async_send_reads(self._async_send_status_read)
                first_poll = False
            # Outside a change, ask for cook reports only when one is late.
            if loop.time() >= self._next_cook_read():
                if self._extra_reads_left and loop.time() >= self._extra_read_at:
                    self._extra_reads_left -= 1
                await self._async_send_reads(self._async_send_cook_read)
            deadline = min(next_read, silent_at, self._next_cook_read())
            try:
                status = await self._async_receive_until(connection, deadline)
            except WeberCloudRequestRejected as exc:
                self._report_failure(exc, error_callback)
                continue
            if status is not None:
                silent_at = loop.time() + HUB_SILENCE_LIMIT
                self.error_kind = "connection"
                try:
                    status_callback(status)
                except Exception as exc:
                    # A report that could not be published is not a socket failure.
                    self._report_failure(exc, error_callback)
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
                self._use_alternate_version()
                silent_at = loop.time() + HUB_SILENCE_LIMIT

    def async_wake(self) -> None:
        """Request an immediate read, or an immediate retry between sockets."""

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
