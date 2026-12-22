"""Persistent read-only Weber companion WebSocket transport."""

from __future__ import annotations

import asyncio
import logging
import ssl
import struct
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from homeassistant.core import HomeAssistant
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from .const import CLOUD_OFFLINE_RETAINED_KEYS, CLOUD_READING_MAX_AGE, MAX_PROBE_SLOTS
from .probe_targets import ProbeTargets
from .programs import (
    PROBE_SESSION,
    PROGRAM_REQUEST,
    PROGRAM_RESPONSE,
    SUPPORTED_PROGRAM_VERSIONS,
)
from .saber_frames import (
    parse_appliance_status_payload,
    parse_cook_session_status_payload,
    parse_tlv,
)
from .weber_cloud import WeberCloudAuthError

LOGGER = logging.getLogger(__name__)

SOCKET_PATH = "/2/messaging/websocket/companion"
ROUTING_HEADER_LENGTH = 35
TRANSPORT_HEADER_LENGTH = 6
MESSAGE_VERSION = 10
# Status/capability reads have no payload. Program reads below permit only a
# physical probe selector; settings and cooking commands remain forbidden.
READ_ONLY_REQUEST_TYPES = frozenset({0x05, 0x07, 0x0E})
STATUS_INTERVAL = 10.0
STATUS_TIMEOUT = 12.0
# A shorter first quiet poll leaves more time to reconnect. Socket setup
# and the replacement read share the remaining freshness window.
ESTABLISHED_POLL_TIMEOUT = 5.0
# After renewing a quiet socket's read-only subscription, reserve most of the
# freshness window for one replacement-socket attempt if cook status is still
# absent. Waiting through another full poll would leave no recovery budget.
POST_RENEWAL_POLL_TIMEOUT = 2.0
FUEL_STATUS_MAX_AGE = 60.0
FUEL_STATUS_TAGS = {"fuel_level": 20, "fuel_percent": 27}
RECONNECT_DELAYS = (1.0, 2.0, 5.0, 10.0, 30.0)
MINIMUM_RECOVERY_RECEIVE_WINDOW = 1.0
# When no socket can be opened at all, the hub cannot be overloaded by a retry.
CONNECT_RETRY_LIMIT = 10.0
CREDENTIAL_REJECTED = "Weber rejected Home Assistant's private companion credential."
SUBSCRIPTION_REQUESTS = (
    (0x0E, b""),
    (0x05, b""),
    (0x07, b""),
    (0x0E, b""),
    (0x05, b""),
    (0x07, b""),
)
# While the hub is silent, repeating the whole bootstrap on every renewal and
# replacement multiplies the load on a hub that is not answering. Ask only for
# current status, and stay near the healthy rate of one status pair every ten
# seconds. A new socket always asks for at least the cook status.
QUIET_SUBSCRIPTION_REQUESTS = ((0x05, b""), (0x07, b""))
QUIET_REQUEST_WINDOW = 60.0
QUIET_REQUESTS_PER_WINDOW = 12

StatusCallback = Callable[[dict[str, Any]], None]
ErrorCallback = Callable[[str], None]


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
        timeout: float = STATUS_TIMEOUT,
        request_timeout: float = 30.0,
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
        self.timeout = timeout
        self.request_timeout = request_timeout
        self.subscribe_delay = subscribe_delay
        self._connection: ClientConnection | None = None
        self._wake_future: asyncio.Future[str | None] | None = None
        self.relay_at_connect: dict[str, str] | None = None
        self._sequence = 1
        self._subscribed = False
        self._closed = False
        self._wake = asyncio.Event()
        self.received_types: list[int] = []
        self.received_messages = 0
        self.ignored_messages = 0
        self.received_cook_statuses = 0
        self.malformed_cook_statuses = 0
        self.duplicate_cook_statuses = 0
        self._last_clocked_cook_report: RoutedMessage | None = None
        self.sent_requests = 0
        self._request_times: deque[float] = deque(maxlen=QUIET_REQUESTS_PER_WINDOW)
        # True from an unanswered read until the next cook report.
        self._hub_quiet = False
        self.last_failure_phase: str | None = None
        self.receive_timeouts: list[dict[str, Any]] = []
        self._receive_window_types: list[int] = []
        self._receive_window_connections: list[dict[str, str | None]] = []
        self.error_kind = "connection"
        self.last_error_type: str | None = None
        self.socket_connections = 0
        self.fast_recoveries = 0
        self.subscription_renewals = 0
        self.cook_only_retries = 0
        self._appliance_status: dict[str, Any] = {}
        self._probe_targets = ProbeTargets()
        self._fuel_sample_times: dict[str, float] = {}
        self._fuel_inherited_fields: set[str] = set()
        self.fuel_level_reports = 0
        self.fuel_level_unknown_reports = 0
        self.fuel_level_changes = 0
        self._last_reported_fuel_level: str | None = None
        self._recovery_started_at: float | None = None
        self._last_cook_status_at: float | None = None
        self.last_recovery_seconds: float | None = None
        self.max_recovery_seconds: float | None = None
        self.fuel_level_code_counts = {
            **{str(code): 0 for code in range(6)},
            "reserved": 0,
        }
        self.fuel_level_invalid_field_count = 0

    @property
    def program_reads_suspended(self) -> bool:
        return self._probe_targets.requests_suspended

    def _next_sequence(self) -> int:
        value = self._sequence
        self._sequence = 1 if value >= 0xFFFFFFFF else value + 1
        return value

    async def _async_connect(self) -> ClientConnection:
        connection = self._connection
        if connection is not None:
            return connection
        self.relay_at_connect = None
        try:
            token = await self.hass.async_add_executor_job(self.cloud_client.token)
        except WeberCloudAuthError as exc:
            raise WeberCloudCredentialError(CREDENTIAL_REJECTED) from exc
        try:
            relay_state = await self._async_wake_messaging()
            if relay_state is not None:
                self.relay_at_connect = {
                    "state": relay_state,
                    "checked_at": datetime.now(timezone.utc).isoformat(),
                }
        except WeberCloudAuthError as exc:
            raise WeberCloudCredentialError(CREDENTIAL_REJECTED) from exc
        except Exception:
            LOGGER.debug("Cloud messaging wake-up failed", exc_info=True)
        ssl_context = await self.hass.async_add_executor_job(ssl.create_default_context)
        try:
            self._connection = await self._async_open_socket(token, ssl_context)
        except InvalidStatus as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status not in {401, 403}:
                raise
            if status == 403:
                raise WeberCloudCredentialError(CREDENTIAL_REJECTED) from exc
            # Weber can revoke a bearer token before it expires. Only a refusal
            # of a fresh one says anything about the stored credential.
            self._connection = await self._async_open_with_fresh_token(ssl_context)
        self._subscribed = False
        self.socket_connections += 1
        return self._connection

    async def _async_open_with_fresh_token(self, ssl_context: ssl.SSLContext) -> ClientConnection:
        try:
            token = await self.hass.async_add_executor_job(self.cloud_client.authenticate)
            return await self._async_open_socket(token, ssl_context)
        except WeberCloudAuthError as exc:
            raise WeberCloudCredentialError(CREDENTIAL_REJECTED) from exc
        except InvalidStatus as exc:
            if getattr(getattr(exc, "response", None), "status_code", None) in {401, 403}:
                raise WeberCloudCredentialError(CREDENTIAL_REJECTED) from exc
            raise

    async def _async_open_socket(self, token: str, ssl_context: ssl.SSLContext) -> ClientConnection:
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
        self._last_cook_status_at = None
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
        sequence = self._next_sequence()
        try:
            await connection.send(
                encode_routed_message(
                    self.cloud_client.config.device_id,
                    self.appliance_id,
                    sequence,
                    type_value,
                    payload,
                    message_version=message_version,
                )
            )
        except Exception:
            self.last_failure_phase = "send"
            raise
        self.sent_requests += 1
        self._request_times.append(asyncio.get_running_loop().time())
        return sequence

    def _quiet_requests_left(self) -> int:
        """Return how many more reads a silent hub should be sent right now."""

        oldest = asyncio.get_running_loop().time() - QUIET_REQUEST_WINDOW
        recent = sum(moment > oldest for moment in self._request_times)
        return QUIET_REQUESTS_PER_WINDOW - recent

    async def _async_subscribe(self) -> None:
        """Initialize telemetry using only capability and current-status reads."""

        requests: tuple[tuple[int, bytes], ...] = SUBSCRIPTION_REQUESTS
        if self._hub_quiet:
            requests = QUIET_SUBSCRIPTION_REQUESTS[: max(1, self._quiet_requests_left())]
        for type_value, payload in requests:
            await self._async_send(type_value, payload, message_version=self.message_version)
            if self.subscribe_delay:
                await asyncio.sleep(self.subscribe_delay)
        self._subscribed = True

    async def _async_receive_status(self, timeout: float | None = None) -> dict[str, Any]:
        """Record timeout context for receive, frame processing, and optional reads."""

        try:
            connection = await self._async_connect()
        except Exception:
            self.last_failure_phase = "connect"
            raise
        self._receive_window_types = []
        self._receive_window_connections = []
        received_before = self.received_messages
        cook_statuses_before = self.received_cook_statuses
        malformed_before = self.malformed_cook_statuses
        duplicates_before = self.duplicate_cook_statuses
        try:
            return await self._async_receive_status_once(connection, timeout)
        except TimeoutError:
            self.last_failure_phase = "status_window_timeout"
            self._hub_quiet = True
            self.receive_timeouts = [
                *self.receive_timeouts[-4:],
                {
                    "messages_before_timeout": self.received_messages - received_before,
                    "cook_statuses_before_timeout": (
                        self.received_cook_statuses - cook_statuses_before
                    ),
                    "malformed_cook_statuses": self.malformed_cook_statuses - malformed_before,
                    "duplicate_cook_statuses": self.duplicate_cook_statuses - duplicates_before,
                    "requests_sent_total": self.sent_requests,
                    "status_message_version": self.message_version,
                    "message_types": list(self._receive_window_types),
                    "appliance_connections": list(self._receive_window_connections),
                    "socket_connections": self.socket_connections,
                    "relay_at_connect": self.relay_at_connect,
                    "occurred_at": datetime.now(timezone.utc).isoformat(),
                },
            ]
            raise
        except Exception:
            self.last_failure_phase = "receive_status"
            raise

    async def _async_receive_status_once(
        self, connection: ClientConnection, timeout: float | None
    ) -> dict[str, Any]:
        async with asyncio.timeout(self.timeout if timeout is None else timeout):
            while True:
                raw = await connection.recv()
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
                    optional_read_pending = self._probe_targets.controller_error(time.monotonic())
                    if self._alternate_status_version is not None and not optional_read_pending:
                        self.message_version, self._alternate_status_version = (
                            self._alternate_status_version,
                            self.message_version,
                        )
                        self._subscribed = False
                    raise WeberCloudRequestRejected("The hub rejected the cloud request.")
                if message.type_value == PROGRAM_RESPONSE:
                    self._probe_targets.receive(
                        message.payload,
                        message.message_version,
                        time.monotonic(),
                    )
                    continue
                if message.type_value == 0x83:
                    fields = parse_tlv(message.payload)
                    if -1 in fields:
                        self.ignored_messages += 1
                        LOGGER.debug("Ignored a malformed appliance status")
                        continue
                    appliance_status = parse_appliance_status_payload(message.payload)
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
                    continue
                if message.type_value == 0x80:
                    try:
                        cook_status = parse_cook_session_status_payload(
                            message.payload, strict=True
                        )
                    except ValueError:
                        self.malformed_cook_statuses += 1
                        continue
                    # A device may reuse a sequence number. Only suppress an
                    # identical report carrying the same boot counter and uptime.
                    clocked = cook_status["boot_count"] is not None and bool(
                        cook_status["time_since_boot_raw"]
                    )
                    if clocked and message == self._last_clocked_cook_report:
                        self.duplicate_cook_statuses += 1
                        continue
                    if message.message_version == self.message_version:
                        self._confirmed_status_version = self.message_version
                        # Keep the legacy fallback available for controllers
                        # whose higher paired version later rejects cloud reads.
                        if message.message_version <= MESSAGE_VERSION:
                            self._alternate_status_version = None
                    self._expire_inherited_fuel()
                    received_at = time.monotonic()
                    for slot in self._probe_targets.sync(
                        cook_status["probes"], message.message_version, received_at
                    ):
                        await self._async_send(
                            PROGRAM_REQUEST,
                            bytes([PROBE_SESSION, slot]),
                            message_version=message.message_version,
                        )
                        self._probe_targets.requested(slot, time.monotonic())
                    if self._recovery_started_at is not None:
                        recovery_seconds = max(0.0, received_at - self._recovery_started_at)
                        self.last_recovery_seconds = recovery_seconds
                        self.max_recovery_seconds = max(
                            self.max_recovery_seconds or 0.0, recovery_seconds
                        )
                        self._recovery_started_at = None
                    self._last_clocked_cook_report = message if clocked else None
                    self._last_cook_status_at = asyncio.get_running_loop().time()
                    self._hub_quiet = False
                    return {
                        **cook_status,
                        **{
                            key: value
                            for key, value in self._appliance_status.items()
                            if key != "kind"
                        },
                    }

    def _status_request_deadline(self) -> float:
        """Bound a poll and its reconnect by the age of the last cook status."""
        deadline = asyncio.get_running_loop().time() + self.request_timeout
        if self._last_cook_status_at is not None:
            deadline = min(deadline, self._last_cook_status_at + CLOUD_READING_MAX_AGE)
        return deadline

    async def async_request_status(self) -> dict[str, Any]:
        """Request one current status without rebuilding the socket."""

        previous_connection = self._connection
        deadline = self._status_request_deadline()
        request_window = asyncio.timeout_at(deadline)
        renew_subscription = False
        try:
            async with request_window:
                while True:
                    try:
                        if renew_subscription:
                            # Sending fewer reads must not shorten the time a
                            # late report has to arrive on this socket.
                            renewal_deadline = (
                                asyncio.get_running_loop().time()
                                + self.subscribe_delay * len(SUBSCRIPTION_REQUESTS)
                                + POST_RENEWAL_POLL_TIMEOUT
                            )
                            connections = self._receive_window_connections
                            if self._quiet_requests_left():
                                if connections and connections[-1] == {
                                    "cloud": "connected",
                                    "wifi": "connected",
                                }:
                                    # This socket still delivers appliance status. Ask
                                    # only for the missing cook report before reconnecting.
                                    await self._async_send(
                                        0x05, message_version=self.message_version
                                    )
                                    self.cook_only_retries += 1
                                    return await self._async_receive_status(
                                        POST_RENEWAL_POLL_TIMEOUT
                                    )
                                self._subscribed = False
                                await self._async_subscribe()
                                self.subscription_renewals += 1
                            return await self._async_receive_status(
                                renewal_deadline - asyncio.get_running_loop().time()
                            )
                        return await self._async_request_status_once()
                    except TimeoutError:
                        if request_window.expired():
                            raise
                        if (
                            self.last_failure_phase != "status_window_timeout"
                            or previous_connection is None
                            or self._connection is not previous_connection
                            or self._last_cook_status_at is None
                        ):
                            raise
                        if not renew_subscription:
                            # A live relay can forget the appliance subscription
                            # while keeping its socket open. Renew only the
                            # read-only subscription on that same socket, inside
                            # this request's existing freshness deadline.
                            renew_subscription = True
                        else:
                            # One short post-renewal poll found no cook status.
                            # Replace the socket now, while the original freshness
                            # window still has time for a successful handshake.
                            return await self._async_recover_status(deadline)
                    except ConnectionClosed, OSError:
                        # Quiet windows are renewed on the same socket above. Only
                        # an actual transport failure gets a fresh-connection attempt.
                        if (
                            previous_connection is None
                            or self._connection is not previous_connection
                        ):
                            raise
                        return await self._async_recover_status(deadline)
        except TimeoutError:
            if request_window.expired():
                self.last_failure_phase = "request_window_timeout"
            raise

    async def _async_recover_status(self, deadline: float) -> dict[str, Any]:
        """Allow one paced retry after a silent replacement or an appliance rejoin."""
        await self._async_close_connection()
        previous_timeout = self.receive_timeouts[-1] if self.receive_timeouts else None
        try:
            status = await self._async_request_status_once()
        except TimeoutError:
            if not self.receive_timeouts or self.receive_timeouts[-1] is previous_timeout:
                raise
            if self.receive_timeouts[-1]["messages_before_timeout"]:
                # The Hub can rejoin the cloud after the replacement sent its
                # initial reads. Only an observed transition warrants a new
                # subscription here. A steady connected flag is insufficient.
                states = self._receive_window_connections
                if not (
                    states
                    and states[-1] == {"cloud": "connected", "wifi": "connected"}
                    and any(s["cloud"] in ("connecting", "disconnected") for s in states[:-1])
                ):
                    raise
            reconnect_delay = RECONNECT_DELAYS[0]
            subscribe_budget = self.subscribe_delay * len(SUBSCRIPTION_REQUESTS)
            minimum_window = reconnect_delay + subscribe_budget + MINIMUM_RECOVERY_RECEIVE_WINDOW
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= minimum_window:
                raise
            await asyncio.sleep(reconnect_delay)
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= subscribe_budget + MINIMUM_RECOVERY_RECEIVE_WINDOW:
                raise
            await self._async_close_connection()
            status = await self._async_request_status_once(receive_timeout=remaining)
        self.fast_recoveries += 1
        return status

    async def _async_request_status_once(
        self, *, receive_timeout: float | None = None
    ) -> dict[str, Any]:
        """Send a status request and wait for a fresh cook-status frame."""

        if self._connection is not None and await self.hass.async_add_executor_job(
            self.cloud_client.token_needs_refresh
        ):
            # Weber bearer tokens expire after roughly 5.8 hours. Rotate the
            # socket before sending again so a long-lived session never relies
            # on an expired upgrade credential.
            await self._async_close_connection()
        if not self._subscribed:
            await self._async_subscribe()
            try:
                return await self._async_receive_status(receive_timeout)
            except WeberCloudRequestRejected:
                # An explicit rejection selects the alternate version when the
                # frame is decoded, including while listening between polls.
                self._subscribed = False
                raise
            except TimeoutError, asyncio.CancelledError:
                # Try the other read version on the normal reconnect schedule
                # until a usable cook report confirms one. The outer request
                # deadline can cancel this receive before its own timeout.
                if (
                    self._alternate_status_version is not None
                    and self._confirmed_status_version != self.message_version
                ):
                    self.message_version, self._alternate_status_version = (
                        self._alternate_status_version,
                        self.message_version,
                    )
                    self._subscribed = False
                raise
        await self._async_send(0x07, message_version=self.message_version)
        await self._async_send(0x05, message_version=self.message_version)
        poll_timeout = ESTABLISHED_POLL_TIMEOUT
        if self._last_cook_status_at is not None:
            # A pushed report can arrive just before this scheduled poll.
            # Allow the next regular report to arrive before renewing.
            age = asyncio.get_running_loop().time() - self._last_cook_status_at
            poll_timeout = max(poll_timeout, STATUS_INTERVAL - age)
        return await self._async_receive_status(poll_timeout)

    async def async_run(
        self,
        status_callback: StatusCallback,
        error_callback: ErrorCallback,
    ) -> None:
        """Keep the socket alive and publish status at the live cadence."""

        delay_index = 0
        held_status: dict[str, Any] | None = None
        try:
            while not self._closed:
                # Preserve a wake request that arrives while network I/O is in
                # progress so the next attempt starts immediately.
                self._wake.clear()
                started = asyncio.get_running_loop().time()
                previous_connection = self._connection
                try:
                    # A report that arrived while a quiet socket was held open is
                    # as good as a poll reply, so do not ask for another one.
                    status = held_status or await self.async_request_status()
                    held_status = None
                    self.error_kind = "connection"
                    status_callback(status)
                    # A replacement can deliver its first report after the old
                    # socket's poll was due. Give the new socket a full report
                    # interval before polling it, or the next timeout can close
                    # it just before the Hub's next periodic report.
                    delay = STATUS_INTERVAL
                    if self._connection is previous_connection:
                        delay -= asyncio.get_running_loop().time() - started
                    await self._async_listen_until_poll(max(1.0, delay), status_callback)
                    # A status followed by another disconnect is not a healthy
                    # poll interval and must not reset escalating backoff.
                    delay_index = 0
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    if self._recovery_started_at is None:
                        self._recovery_started_at = time.monotonic()
                    self.error_kind = (
                        "credentials"
                        if isinstance(exc, WeberCloudCredentialError)
                        else "connection"
                    )
                    self.last_error_type = type(exc).__name__
                    detail = str(exc) or "No response before the connection deadline"
                    error_callback(
                        f"Weber Cloud connection failed ({self.last_error_type}): {detail}"
                    )
                    delay = RECONNECT_DELAYS[min(delay_index, len(RECONNECT_DELAYS) - 1)]
                    delay_index += 1
                    if isinstance(exc, TimeoutError) and self._connection is not None:
                        # The hub was silent, but the socket did not fail.
                        self._hub_quiet = True
                        held_status = await self._async_hold_quiet_socket(delay)
                        continue
                    if self._connection is None and self.error_kind != "credentials":
                        delay = min(delay, CONNECT_RETRY_LIMIT)
                    await self._async_close_connection()
                else:
                    continue
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=delay)
                except TimeoutError:
                    pass
        finally:
            await self.async_close()

    async def _async_hold_quiet_socket(self, delay: float) -> dict[str, Any] | None:
        """Keep listening on a quiet socket until its replacement is due.

        The hub can keep pushing cook reports while it leaves reads unanswered.
        Closing first would discard any report sent during the reconnect delay.
        Return a report that arrives in time. Otherwise close the socket when
        the delay ends, so a dead one is never kept longer than the backoff.
        """

        deadline = asyncio.get_running_loop().time() + delay
        receiver = asyncio.create_task(self._async_receive_status(delay + 1))
        wake = asyncio.create_task(self._wake.wait())
        try:
            await asyncio.wait((receiver, wake), timeout=delay, return_when=asyncio.FIRST_COMPLETED)
            if receiver.done():
                try:
                    return receiver.result()
                except Exception:
                    LOGGER.debug("The quiet cloud socket failed", exc_info=True)
            await self._async_close_connection()
            # A socket that fails early must not shorten the backoff.
            remaining = deadline - asyncio.get_running_loop().time()
            await asyncio.wait((wake,), timeout=max(0.0, remaining))
            return None
        finally:
            receiver.cancel()
            wake.cancel()
            await asyncio.gather(receiver, wake, return_exceptions=True)

    async def _async_listen_until_poll(self, delay: float, status_callback: StatusCallback) -> None:
        """Consume unsolicited frames between polls without overlapping readers.

        Status changes and optional program replies can arrive at any time.
        Sleeping with those frames queued makes old sessions look fresh and can
        let a valid program reply outlive its request window before we read it.
        """
        deadline = asyncio.get_running_loop().time() + delay
        recovered = False
        while not self._closed and not self._wake.is_set():
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                return
            # The listener owns this socket until the next poll boundary. Give
            # its receive operation slightly longer than that boundary so a
            # quiet interval cannot be mistaken for a dead connection.
            receiver = asyncio.create_task(
                self._async_receive_status(max(self.timeout, remaining + 1))
            )
            wake = asyncio.create_task(self._wake.wait())
            try:
                done, _ = await asyncio.wait(
                    (receiver, wake), timeout=remaining, return_when=asyncio.FIRST_COMPLETED
                )
                if receiver in done:
                    try:
                        status = receiver.result()
                    except TimeoutError:
                        # A quiet listener window ends at the next polling
                        # boundary. It is not evidence of a dead WebSocket.
                        return
                    except ConnectionClosed, OSError:
                        if self._closed or self._wake.is_set():
                            return
                        if recovered:
                            # A flapping replacement must use normal backoff,
                            # not start another handshake in this poll window.
                            raise
                        recovered = True
                        # Preserve the same bounded one-shot recovery used by
                        # polling when a persistent socket closes between polls.
                        recovery_deadline = self._status_request_deadline()
                        recovery_window = asyncio.timeout_at(recovery_deadline)
                        try:
                            async with recovery_window:
                                status = await self._async_recover_status(recovery_deadline)
                        except TimeoutError:
                            if recovery_window.expired():
                                self.last_failure_phase = "recovery_window_timeout"
                            raise
                        deadline = asyncio.get_running_loop().time() + STATUS_INTERVAL
                    status_callback(status)
                if wake in done or not done:
                    return
            finally:
                # websockets recv cancellation preserves the next message.
                # Finish cancellation before the next poll can start a reader.
                receiver.cancel()
                wake.cancel()
                await asyncio.gather(receiver, wake, return_exceptions=True)

    def async_wake(self) -> None:
        """Request an immediate cloud retry."""

        self._wake.set()

    async def async_close(self) -> None:
        """Close the config-entry-owned companion socket."""

        self._closed = True
        self._wake.set()
        await self._async_close_connection()
