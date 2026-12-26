"""Weber GATT protocol over Home Assistant's local and proxy scanners."""

from __future__ import annotations

import asyncio
import logging
import secrets
from collections.abc import Callable
from typing import Any

from bleak import BleakClient
from bleak.backends import BleakBackend
from bleak.backends.device import BLEDevice
from bleak.exc import BleakCharacteristicNotFoundError, BleakError
from bleak_retry_connector import (
    BleakClientWithServiceCache,
    BleakOutOfConnectionSlotsError,
    establish_connection,
)
from homeassistant.components import bluetooth
from homeassistant.core import HomeAssistant

from .const import NAME
from .models import (
    BluetoothFrameSummary,
    CompanionIdentity,
    PairingResult,
    ServiceListSummary,
)
from .pairing_storage import PairingKeyStore
from .programs import NEWEST_PROGRAM_VERSION, SUPPORTED_PROGRAM_VERSIONS
from .saber_frames import (
    APPLIANCE_SERVICE_UUID,
    COMMAND_UUID,
    NOTIFICATION_UUID,
    RESPONSE_UUID,
    SESSION_UUID,
    STATUS_UUID,
    build_command_frame,
    build_handshake_body,
    build_pairing_body,
    crc8,
    decode_hex_frame,
)
from .silabs_frames import SiLabsFrameError, parse_incoming_frame
from .silabs_pairing import SiLabsPairingResult, async_pair_exchange, async_resume_exchange
from .silabs_secure import (
    HANDSHAKE_GREETING,
    HANDSHAKE_SUCCESS,
    PAIRING_REQUEST,
    SiLabsExchange,
    SiLabsSecurityError,
    SiLabsSigningKeys,
)
from .support import SupportEvent
from .transport_family import (
    PORTABLE_SERVICE_UUID,
    PORTABLE_TEMPERATURE_UUID,
    Qualification,
    TransportEvidence,
    TransportFamily,
    classify_service_shapes,
    has_appliance_channels,
)

_LOGGER = logging.getLogger(__name__)
CONNECTION_TIMEOUT = 30.0
# A hub that was just switched on, or just released by the Weber app, can take
# several seconds to advertise again. Setup waits this long before giving up.
ADVERTISEMENT_WAIT_SECONDS = 15
# BlueZ can report "services resolved" before it has published the services.
# They normally follow within milliseconds, on the same connection.
SERVICE_LIST_TIMEOUT = 3.0
SERVICE_LIST_INTERVAL = 0.25
HANDSHAKE_RESPONSE_TIMEOUT = 10.0
MAX_GREETINGS = 3
PAIRING_RESPONSE_TYPES = frozenset({0x85, 0x87, 0xF0, 0xF1, 0xF2})
MAX_PAIRING_NOTIFICATIONS = 8


class WeberBluetoothError(RuntimeError):
    """A hub was unavailable or returned an invalid protocol response."""


class _IncompleteGattServices(WeberBluetoothError):
    """The appliance service is visible but its mandatory channels are missing."""


class _LinkLostError(WeberBluetoothError):
    """The controller dropped the connection that was in use.

    ``frame_summary`` describes the last reply that could not be used, if any.
    """

    def __init__(self, frame_summary: BluetoothFrameSummary | None = None) -> None:
        super().__init__("The appliance closed the Bluetooth connection before it answered.")
        self.frame_summary = frame_summary


class WeberBluetoothTelemetryError(WeberBluetoothError):
    """An unauthenticated status frame appeared on the setup-only channel."""


class WeberBluetoothFrameError(WeberBluetoothError):
    """A rejected frame with privacy-safe structural evidence for support."""

    def __init__(self, message: str, data: bytes, decoded: dict[str, Any]) -> None:
        super().__init__(message)
        envelope = decoded.get("envelope") or {}
        self.frame_summary = BluetoothFrameSummary(
            received_bytes=len(data),
            transport_present="length_ok" in decoded,
            transport_length_ok=decoded.get("length_ok"),
            transport_has_extra=bool(decoded.get("extra_hex")),
            envelope_present=bool(envelope),
            envelope_crc_ok=envelope.get("crc_ok"),
            envelope_tail_ok=envelope.get("tail_byte") == 0x54 if envelope else None,
            envelope_body_length=envelope.get("body_length"),
            envelope_has_nonzero_count=bool(envelope["message_count"]) if envelope else None,
            envelope_has_nonzero_check_byte=bool(envelope["verification_code"])
            if envelope
            else None,
        )


def generate_identity() -> CompanionIdentity:
    """Generate the opaque identity shape used by the official companion."""

    return CompanionIdentity(
        companion_id=secrets.token_hex(16),
        public_key=secrets.token_hex(64),
    )


def _decoded(data: bytes) -> dict[str, Any]:
    return decode_hex_frame(data.hex(":"))


def _payload(data: bytes) -> tuple[int | None, dict[str, Any] | None]:
    """Decode a structurally valid plaintext appliance payload.

    The hub wraps every local message in both a transport frame and a Saber
    envelope. Never parse a plausible body out of a truncated, corrupted, or
    concatenated frame. Structural checks do not authenticate the peer, so
    callers must also enforce the message types allowed in their trust flow.
    """

    decoded = _decoded(data)
    if decoded.get("length_ok") is not True or decoded.get("extra_hex"):
        raise WeberBluetoothFrameError(
            "The hub returned an invalid transport frame.", data, decoded
        )
    envelope = decoded.get("envelope") or {}
    if (
        envelope.get("crc_ok") is not True
        or envelope.get("tail_byte") != 0x54
        or envelope.get("extra_hex")
        or envelope.get("message_type") != 0
    ):
        raise WeberBluetoothFrameError(
            "The hub returned a corrupted protocol envelope.", data, decoded
        )
    candidate = envelope.get("body_plain_candidate")
    if not isinstance(candidate, dict):
        raise WeberBluetoothFrameError(
            "The hub returned an unsupported encrypted or undecodable response.", data, decoded
        )
    return (
        candidate.get("type_value"),
        candidate.get("parsed_payload"),
    )


def _pairing_payload(data: bytes) -> tuple[int, dict[str, Any] | None]:
    """Accept only setup messages eligible for later cloud association checks."""

    type_value, parsed = _payload(data)
    if type_value not in PAIRING_RESPONSE_TYPES:
        raise WeberBluetoothTelemetryError(
            "Ignored unauthenticated Bluetooth telemetry during companion pairing."
        )
    return type_value, parsed


def _refused_version(data: bytes, parsed: dict[str, Any] | None) -> int | None:
    """Return the version a controller asked for when it refused ours."""

    if not isinstance(parsed, dict) or parsed.get("error_type") != "UNSUPPORTED_MESSAGE_VERSION":
        return None
    version: int = _decoded(data)["envelope"]["body_plain_candidate"]["message_version"]
    return version


def _lower_pairing_version(current: int, named: int) -> int:
    """Use a supported lower suggestion or step down by one on explicit refusal."""

    if current == SUPPORTED_PROGRAM_VERSIONS[0]:
        raise WeberBluetoothError(
            "The hub refused every message version that Home Assistant can use. "
            "Update the hub in the Weber app, then try pairing again."
        )
    return named if named in SUPPORTED_PROGRAM_VERSIONS and named < current else current - 1


def _is_pairing_response_frame(data: bytes) -> bool:
    """Recognize a complete plaintext pairing reply without decoding its payload."""

    if (
        len(data) < 16
        or data[6] != 0xAB
        or data[7] != 0
        or data[8] != 0
        or data[9] != 0
        or data[-1] != 0x54
    ):
        return False
    body_length = int.from_bytes(data[10:12], "little")
    type_value = data[13]
    minimum_body_length = 83 if type_value == 0x85 else 2
    return (
        int.from_bytes(data[4:6], "little") == len(data) - 6
        and type_value in PAIRING_RESPONSE_TYPES
        and body_length >= minimum_body_length
        and len(data) == 14 + body_length
        and data[-2] == crc8(data[7:-2])
    )


def _notification_callback(
    replies: asyncio.Queue[bytes],
    pairing_replies: asyncio.Queue[bytes] | None = None,
) -> Callable[[Any, bytearray], None]:
    """Keep bounded recent notifications and reserve a queue for pairing replies."""

    def notify(_sender: Any, data: bytearray) -> None:
        frame = bytes(data)
        target = (
            pairing_replies
            if pairing_replies is not None and _is_pairing_response_frame(frame)
            else replies
        )
        if target.full():
            try:
                target.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            target.put_nowait(frame)
        except asyncio.QueueFull:
            pass

    return notify


async def _async_wait_for_device(hass: HomeAssistant, address: str) -> BLEDevice | None:
    """Return the hub's connectable route, waiting briefly for an advertisement."""

    def current_route() -> BLEDevice | None:
        return bluetooth.async_ble_device_from_address(hass, address, connectable=True)

    if (device := current_route()) is not None:
        return device
    try:
        await bluetooth.async_process_advertisements(
            hass,
            lambda _service_info: current_route() is not None,
            bluetooth.BluetoothCallbackMatcher(address=address, connectable=True),
            bluetooth.BluetoothScanningMode.ACTIVE,
            ADVERTISEMENT_WAIT_SECONDS,
        )
    except TimeoutError:
        pass
    return current_route()


async def _connect(
    hass: HomeAssistant,
    address: str,
    *,
    max_attempts: int = 1,
    use_services_cache: bool = True,
    disconnected_callback: Callable[[BleakClient], None] | None = None,
    connection_callback: Callable[[str | None], None] | None = None,
    service_list_callback: Callable[[ServiceListSummary], None] | None = None,
) -> BleakClientWithServiceCache:
    device = await _async_wait_for_device(hass, address)
    if device is None:
        # Home Assistant's own explanation names the person's adapters and proxies.
        raise WeberBluetoothError(
            "The hub is not reachable from an active Home Assistant Bluetooth adapter or proxy. "
            "No pairing request was sent. "
            + (
                "One can see it but can't connect to it now. Free a connection, or move an "
                "adapter or active proxy closer."
                if bluetooth.async_address_present(hass, address, connectable=False)
                else "None can see it. Wake the hub, bring it closer and close the Weber app."
            )
        )
    try:
        links_left = max_attempts
        while True:
            links_left -= 1
            client = await establish_connection(
                BleakClientWithServiceCache,
                device,
                NAME,
                disconnected_callback=disconnected_callback,
                # Live reads already retry on the coordinator cadence. Keeping one
                # connector attempt prevents a sleeping hub or a starting proxy
                # from holding up Home Assistant startup for several minutes.
                max_attempts=max_attempts,
                use_services_cache=use_services_cache,
                # ESPHome proxies may need multiple scan windows before the remote
                # GATT link is allocated. Ten seconds was enough for local radios
                # but cancelled healthy proxy attempts before they could finish.
                timeout=CONNECTION_TIMEOUT,
            )
            if connection_callback is not None:
                scanner = getattr(client, "_connected_scanner", None)
                source = getattr(scanner, "source", None)
                try:
                    connection_callback(source if isinstance(source, str) else None)
                except Exception:
                    _LOGGER.debug("Could not record the connected Bluetooth route", exc_info=True)
            try:
                link_lost = await _async_settle_service_list(client, service_list_callback)
            except BaseException:
                # The caller never receives this client, so it cannot release it.
                await _safe_disconnect(client)
                raise
            if not (link_lost and links_left):
                return client
            await _safe_disconnect(client)
    except BleakOutOfConnectionSlotsError as exc:
        raise WeberBluetoothError(
            "Every Bluetooth proxy connection slot is busy. No pairing request was sent. "
            "Free a slot before you try again."
        ) from exc
    except (BleakError, TimeoutError) as exc:
        raise WeberBluetoothError(
            "The Bluetooth connection could not be established. No pairing request was sent. "
            "Make sure the device is in range before you try again."
        ) from exc


async def _safe_disconnect(client: BleakClient) -> None:
    try:
        async with asyncio.timeout(5.0):
            await client.disconnect()
    except Exception:
        _LOGGER.debug("Could not disconnect from the Weber hub cleanly", exc_info=True)


async def _clear_gatt_cache(client: BleakClientWithServiceCache) -> None:
    # Some proxies return a cached GATT table even with use_services_cache=False.
    # Keep Home Assistant's advertisement history so reconnect can find the route.
    try:
        async with asyncio.timeout(5.0):
            await client.clear_cache()
    except Exception:
        _LOGGER.debug("Could not clear Weber GATT services cache", exc_info=True)


_GATT_QUALIFICATION_CHARACTERISTICS = {
    APPLIANCE_SERVICE_UUID: {COMMAND_UUID, RESPONSE_UUID, SESSION_UUID, NOTIFICATION_UUID},
    PORTABLE_SERVICE_UUID: {PORTABLE_TEMPERATURE_UUID},
}


def _gatt_shapes(client: BleakClientWithServiceCache) -> dict[str, set[str]]:
    shapes: dict[str, set[str]] = {}
    for service in client.services.services.values():
        service_uuid = service.uuid.lower()
        shapes[service_uuid] = set()
        expected = _GATT_QUALIFICATION_CHARACTERISTICS.get(service_uuid, set())
        for characteristic in service.characteristics:
            uuid = characteristic.uuid.lower()
            if uuid in expected:
                shapes[uuid] = set(characteristic.properties)
    return shapes


def _service_table(client: BleakClientWithServiceCache) -> frozenset[tuple[str, ...]]:
    """Identify every listed service and characteristic, to notice late arrivals."""
    table: set[tuple[str, ...]] = set()
    for service in client.services.services.values():
        table.add((service.uuid,))
        for characteristic in service.characteristics:
            table.add((service.uuid, characteristic.uuid, *sorted(characteristic.properties)))
    return frozenset(table)


def _missing_channels(shapes: dict[str, set[str]]) -> tuple[str, ...]:
    """Name what a recognized Weber table still lacks; empty means complete."""
    if PORTABLE_SERVICE_UUID in shapes and shapes.get(PORTABLE_TEMPERATURE_UUID):
        return ()
    checks = (
        ("service", APPLIANCE_SERVICE_UUID in shapes),
        ("command", "write" in shapes.get(COMMAND_UUID, set())),
        ("response", bool(shapes.get(RESPONSE_UUID, set()) & {"read", "notify", "indicate"})),
    )
    return tuple(name for name, present in checks if not present)


async def _async_reread_services(client: BleakClientWithServiceCache) -> bool:
    """Rebuild the local adapter's service list on the open connection.

    Bleak builds the list once, as soon as BlueZ reports it resolved, and has no
    public way to build it again. Keep the first list if a rebuild fails.
    """
    backend: Any = client._backend
    previous = backend.services
    backend.services = None
    try:
        async with asyncio.timeout(SERVICE_LIST_TIMEOUT):
            await backend._get_services()
    except Exception:
        # These are Bleak internals. If they change, pair with the first list.
        _LOGGER.debug("Could not read the Weber GATT services again", exc_info=True)
        return False
    finally:
        if backend.services is None:
            backend.services = previous
    return True


async def _async_settle_service_list(
    client: BleakClientWithServiceCache,
    callback: Callable[[ServiceListSummary], None] | None,
) -> bool:
    """Wait for a local adapter's list to fill; return whether that link dropped.

    A list is ready once it has the pairing channels and a second reading adds
    nothing. Proxies send the whole list in one reply, so theirs is only recorded.
    """
    local = getattr(client, "backend_id", None) == BleakBackend.BLUEZ_DBUS
    if not local and callback is None:
        return False
    loop = asyncio.get_running_loop()
    started = loop.time()
    settled, link_lost = False, not client.is_connected
    first = shapes = {} if link_lost else _gatt_shapes(client)
    first_count = count = 0 if link_lost else len(client.services.services)
    if local and not link_lost:
        table = _service_table(client)
        while loop.time() - started < SERVICE_LIST_TIMEOUT:
            await asyncio.sleep(SERVICE_LIST_INTERVAL)
            if not client.is_connected:
                link_lost = True
                break
            if not await _async_reread_services(client):
                link_lost = not client.is_connected
                break
            shapes, previous = _gatt_shapes(client), table
            table = _service_table(client)
            count = len(client.services.services)
            if table == previous and not _missing_channels(shapes):
                settled = True
                break
    if callback is not None:
        callback(
            ServiceListSummary(
                local_adapter=local,
                first_services=first_count,
                first_complete=not _missing_channels(first),
                services=count,
                complete=not _missing_channels(shapes),
                settled=settled,
                link_lost=link_lost,
                seconds=loop.time() - started,
                missing=_missing_channels(shapes),
            )
        )
    return local and link_lost


def _incomplete_appliance_services(shapes: dict[str, set[str]]) -> bool:
    return not shapes or (APPLIANCE_SERVICE_UUID in shapes and not has_appliance_channels(shapes))


def _verify_gatt_family(client: BleakClientWithServiceCache, family: TransportFamily) -> None:
    """Check the actual pairing link still presents the qualified wire family."""
    unresolved = TransportEvidence(family, Qualification.NEEDS_GATT, verify_gatt_family=True)
    shapes = _gatt_shapes(client)
    if _incomplete_appliance_services(shapes):
        raise _IncompleteGattServices(
            "The hub connected, but its Bluetooth services were not ready. "
            "Wake the hub and try pairing again."
        )
    if classify_service_shapes(unresolved, shapes).family is not family:
        raise WeberBluetoothError(
            "The controller's Bluetooth protocol could not be verified on this connection."
        )


async def async_qualify_gatt(
    hass: HomeAssistant, address: str, evidence: TransportEvidence
) -> TransportEvidence:
    """Use the GATT table to classify the controller without sending commands."""

    client: BleakClientWithServiceCache | None = None
    try:
        client = await _connect(hass, address, use_services_cache=False)
        shapes = _gatt_shapes(client)
        if _incomplete_appliance_services(shapes):
            await _clear_gatt_cache(client)
            await _safe_disconnect(client)
            client = None
            await asyncio.sleep(1.0)
            client = await _connect(hass, address, use_services_cache=False)
            shapes = _gatt_shapes(client)
        return classify_service_shapes(evidence, shapes)
    except (BleakError, TimeoutError) as exc:
        raise WeberBluetoothError(
            "The controller's Bluetooth services could not be checked."
        ) from exc
    finally:
        if client is not None:
            await _safe_disconnect(client)


class _LinkWatch:
    """Report a drop of the returned connection only.

    The connector reuses one disconnect callback for every attempt and
    disconnects abandoned attempts itself, so a callback from any client other
    than the one finally returned says nothing about the live link.
    """

    def __init__(self) -> None:
        self.lost = asyncio.Event()
        self._client: BleakClient | None = None

    def bind(self, client: BleakClientWithServiceCache) -> BleakClientWithServiceCache:
        self._client = client
        # The link can already be gone, and its callback came before this call.
        if not client.is_connected:
            self.lost.set()
        return client

    def __call__(self, client: BleakClient) -> None:
        if client is self._client:
            self.lost.set()


class GattResponseChannel:
    """Bounded response stream using properties on the selected GATT table.

    Wait for notified approval without polling a subscribed characteristic.
    The controller can signal a long read with an empty or truncated
    notification. A failed subscription falls back to bounded polling.
    """

    def __init__(
        self,
        client: BleakClientWithServiceCache,
        response_uuid: str,
        link_lost: asyncio.Event | None = None,
    ) -> None:
        self.client = client
        self.response_uuid = response_uuid
        self._queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=MAX_PAIRING_NOTIFICATIONS)
        self._link_lost = link_lost or asyncio.Event()
        self._polling = False
        self._last_read = b""
        self._pre_request_value = b""
        self._needs_approval_prefix = False
        self._can_read = False
        self._listen_to_status = False

    async def async_open(self) -> None:
        characteristic = self.client.services.get_characteristic(self.response_uuid)
        if characteristic is None:
            raise WeberBluetoothError("The controller's response characteristic is missing.")
        self._can_read = "read" in characteristic.properties
        can_notify = bool({"notify", "indicate"}.intersection(characteristic.properties))
        if not self._can_read and not can_notify:
            raise WeberBluetoothError("The controller has no usable response channel.")
        self._polling = not can_notify
        if can_notify:
            try:
                async with asyncio.timeout(CONNECTION_TIMEOUT):
                    await self.client.start_notify(
                        self.response_uuid, _notification_callback(self._queue)
                    )
            except BleakError, TimeoutError:
                if not self._can_read:
                    raise
                self._polling = True

        # SiLabs delivers messages on RESPONSE and optionally STATUS. Subscribe
        # before the timed exchange, but ignore STATUS until the secure greeting.
        status = self.client.services.get_characteristic(STATUS_UUID)
        if status is not None and {"notify", "indicate"}.intersection(status.properties):
            enqueue = _notification_callback(self._queue)

            def on_status(sender: Any, data: bytearray) -> None:
                if not self._listen_to_status:
                    return
                frame = bytes(data)
                # Empty and truncated notifications ask for a long read of RESPONSE.
                if (
                    frame
                    and frame != bytes((HANDSHAKE_SUCCESS,))
                    and not self._is_long_read_signal(frame)
                ):
                    try:
                        parse_incoming_frame(frame)
                    except SiLabsFrameError:
                        _LOGGER.debug("Ignoring malformed SiLabs status notification")
                        return
                enqueue(sender, data)

            try:
                async with asyncio.timeout(CONNECTION_TIMEOUT):
                    await self.client.start_notify(STATUS_UUID, on_status)
            except BleakError, TimeoutError:
                _LOGGER.debug("Optional SiLabs status subscription unavailable")

    async def async_write(self, data: bytes) -> None:
        command = self.client.services.get_characteristic(COMMAND_UUID)
        if command is None or "write" not in command.properties:
            raise WeberBluetoothError("The controller has no usable command channel.")
        is_plain_message = (
            len(data) >= 9 and data[6] == 0 and len(data) == 7 + int.from_bytes(data[4:6], "little")
        )
        is_pairing_request = is_plain_message and data[8] == PAIRING_REQUEST
        if is_plain_message:
            self._listen_to_status = data[8] == HANDSHAKE_GREETING
        self._pre_request_value = b""
        # A subscribed route has no pre-write read. An empty notification
        # cannot identify the current plaintext approval on that route.
        self._needs_approval_prefix = is_pairing_request and not self._polling
        if is_pairing_request:
            if self._polling:
                baseline = await self._read_before_link_loss()
                if baseline is None:
                    await asyncio.sleep(0.25)
                    baseline = await self._read_before_link_loss()
                if baseline is None:
                    raise WeberBluetoothError(
                        "The controller's pairing response could not be checked before requesting approval."
                    )
                self._pre_request_value = baseline
            self._discard_queued_responses()
        async with asyncio.timeout(CONNECTION_TIMEOUT):
            await self.client.write_gatt_char(COMMAND_UUID, data, response=True)

    async def async_receive(self) -> bytes:
        while True:
            # Even a subscription that reported an error may deliver replies.
            if self._polling and self._queue.empty():
                data = await self._read_before_link_loss()
                if data is None:
                    data = b""
            else:
                notification = await self._next_notification()
                data = await self._notification_data(notification)
            if self._is_new_response(data):
                self._last_read = data
                return data
            if self._polling:
                await asyncio.sleep(0.25)

    async def _notification_data(self, notification: bytes) -> bytes:
        """Read the full value only when the controller signals a long response."""

        while not notification or self._is_long_read_signal(notification):
            if not self._can_read or (not notification and self._needs_approval_prefix):
                _LOGGER.debug("SiLabs long response needs a readable, identifiable notification")
                return b""

            read = asyncio.create_task(self._retry_long_read(notification))
            # Queue.get consumes its item when the task finishes. Racing it
            # directly avoids losing an item inside a cancelled nested waiter.
            notified = asyncio.create_task(self._queue.get())
            try:
                await asyncio.wait((read, notified), return_when=asyncio.FIRST_COMPLETED)
                if not notified.done():
                    return read.result()
                newer = notified.result()
                if newer or not self._needs_approval_prefix:
                    notification = newer
            finally:
                for task in (read, notified):
                    task.cancel()
                await asyncio.gather(read, notified, return_exceptions=True)
        return notification

    def _is_new_response(self, data: bytes) -> bool:
        # Keep the pre-write value excluded even after unrelated frames arrive.
        return bool(data) and data not in (self._pre_request_value, self._last_read)

    async def _retry_long_read(self, expected_prefix: bytes) -> bytes:
        while True:
            response = await self._read_before_link_loss()
            if (
                response is not None
                and self._is_new_response(response)
                and response.startswith(expected_prefix)
            ):
                try:
                    parse_incoming_frame(response)
                except SiLabsFrameError:
                    _LOGGER.debug("SiLabs long read did not return a complete frame")
                else:
                    return response
            else:
                _LOGGER.debug("SiLabs long read has not returned a new matching frame")
            await asyncio.sleep(0.25)

    @staticmethod
    def _is_long_read_signal(notification: bytes) -> bool:
        return (
            len(notification) >= 7
            and notification[6] in (0, 1)
            and int.from_bytes(notification[4:6], "little") > len(notification) - 7
        )

    def _discard_queued_responses(self) -> None:
        while True:
            try:
                self._queue.get_nowait()
            except asyncio.QueueEmpty:
                return

    async def _read_before_link_loss(self) -> bytes | None:
        """Perform one GATT read while keeping disconnect handling prompt."""

        self._raise_if_link_lost()
        read = asyncio.ensure_future(self._read())
        lost = asyncio.ensure_future(self._link_lost.wait())
        try:
            done, _pending = await asyncio.wait((read, lost), return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (read, lost):
                if not task.done():
                    task.cancel()
            await asyncio.gather(read, lost, return_exceptions=True)
        if read in done:
            return read.result()
        raise _LinkLostError

    async def _read(self) -> bytes | None:
        try:
            async with asyncio.timeout(CONNECTION_TIMEOUT):
                return bytes(await self.client.read_gatt_char(self.response_uuid))
        except BleakCharacteristicNotFoundError:
            raise
        except BleakError, TimeoutError:
            self._raise_if_link_lost()
            _LOGGER.debug("Weber response read gave no answer yet", exc_info=True)
            return None

    def _raise_if_link_lost(self) -> None:
        if self._link_lost.is_set():
            raise _LinkLostError

    async def _next_notification(self) -> bytes:
        """Wait for a notification, ending at once if the link drops first."""

        while True:
            try:
                return self._queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
            self._raise_if_link_lost()
            getter = asyncio.ensure_future(self._queue.get())
            lost = asyncio.ensure_future(self._link_lost.wait())
            try:
                done, _pending = await asyncio.wait(
                    (getter, lost), return_when=asyncio.FIRST_COMPLETED
                )
            finally:
                getter.cancel()
                lost.cancel()
            if getter in done:
                return getter.result()


async def async_pair_silabs(
    hass: HomeAssistant,
    address: str,
    identity: CompanionIdentity,
    keys: SiLabsSigningKeys,
    *,
    confirmation_timeout: float = 60.0,
    progress_callback: Callable[[SupportEvent], None] | None = None,
    connection_callback: Callable[[str | None], None] | None = None,
    service_list_callback: Callable[[ServiceListSummary], None] | None = None,
    verify_gatt_family: bool = False,
) -> SiLabsPairingResult:
    """Pair a SiLabs appliance through the same HA adapter/proxy routing."""

    client: BleakClientWithServiceCache | None = None
    try:
        exchange = SiLabsExchange(bytes.fromhex(identity.companion_id), NAME, keys)
        if keys.public_key.hex() != identity.public_key:
            raise SiLabsSecurityError("The SiLabs companion public key does not match.")
        refresh_available = True
        while True:
            watch = _LinkWatch()
            client = watch.bind(
                await _connect(
                    hass,
                    address,
                    max_attempts=3,
                    use_services_cache=False,
                    disconnected_callback=watch,
                    connection_callback=connection_callback,
                    service_list_callback=service_list_callback,
                )
            )
            try:
                if verify_gatt_family:
                    _verify_gatt_family(client, TransportFamily.SILABS_APPLIANCE)
            except _IncompleteGattServices:
                if not refresh_available:
                    raise
                refresh_available = False
                await _clear_gatt_cache(client)
                await _safe_disconnect(client)
                client = None
                await asyncio.sleep(1.0)
                continue
            break
        channel = GattResponseChannel(client, RESPONSE_UUID, watch.lost)
        await channel.async_open()
        if progress_callback is not None:
            progress_callback(SupportEvent.SERVICES)
        return await async_pair_exchange(
            channel,
            exchange,
            confirmation_timeout=confirmation_timeout,
            progress_callback=progress_callback,
        )
    except (SiLabsSecurityError, SiLabsFrameError) as exc:
        raise WeberBluetoothError(str(exc)) from exc
    except ValueError as exc:
        # Another library wrote this text, so it can hold anything.
        raise WeberBluetoothError(
            "The SiLabs exchange used an invalid value, so "
            "pairing did not finish. Wake the device and try pairing again."
        ) from exc
    except (BleakError, TimeoutError) as exc:
        raise WeberBluetoothError("The SiLabs pairing transport failed or timed out.") from exc
    finally:
        if client is not None:
            await _safe_disconnect(client)


async def async_reconnect_silabs(
    hass: HomeAssistant, address: str, reference: str, appliance_id: str
) -> dict[str, int]:
    """Resume stored keys and negotiate capabilities without re-pairing."""

    client: BleakClientWithServiceCache | None = None
    try:
        credentials = await PairingKeyStore(hass, reference).async_load(appliance_id)
        watch = _LinkWatch()
        client = watch.bind(
            await _connect(
                hass,
                address,
                use_services_cache=False,
                disconnected_callback=watch,
            )
        )
        channel = GattResponseChannel(client, RESPONSE_UUID, watch.lost)
        await channel.async_open()
        return await async_resume_exchange(channel, credentials)
    except (SiLabsSecurityError, SiLabsFrameError) as exc:
        raise WeberBluetoothError(str(exc)) from exc
    except ValueError as exc:
        # Another library wrote this text, so it can hold anything.
        raise WeberBluetoothError(
            "The SiLabs exchange used an invalid value, so "
            "the reconnect did not finish. Wake the device and try again."
        ) from exc
    except (BleakError, TimeoutError) as exc:
        raise WeberBluetoothError("The SiLabs reconnect transport failed or timed out.") from exc
    finally:
        if client is not None:
            await _safe_disconnect(client)


async def async_pair(
    hass: HomeAssistant,
    address: str,
    identity: CompanionIdentity,
    *,
    display_name: str = "Home Assistant",
    initial_version: int = NEWEST_PROGRAM_VERSION,
    confirmation_timeout: float = 60.0,
    progress_callback: Callable[[SupportEvent], None] | None = None,
    connection_callback: Callable[[str | None], None] | None = None,
    service_list_callback: Callable[[ServiceListSummary], None] | None = None,
    verify_gatt_family: bool = False,
) -> PairingResult:
    """Pair Home Assistant after the user confirms on the physical hub."""

    if initial_version not in SUPPORTED_PROGRAM_VERSIONS:
        initial_version = NEWEST_PROGRAM_VERSION
    refusals: set[bytes] = set()
    replies: asyncio.Queue[bytes] = asyncio.Queue(maxsize=MAX_PAIRING_NOTIFICATIONS)
    pairing_replies: asyncio.Queue[bytes] = asyncio.Queue(maxsize=MAX_PAIRING_NOTIFICATIONS)
    last_polled_response = b""
    response_can_read = False
    watch = _LinkWatch()
    unusable_reply: BluetoothFrameSummary | None = None

    async def send_greeting(link: BleakClientWithServiceCache, sequence: int, version: int) -> None:
        greeting = build_command_frame(
            sequence,
            version,
            0x70,
            build_handshake_body(identity.companion_id, secrets.token_bytes(32)),
        )
        async with asyncio.timeout(CONNECTION_TIMEOUT):
            await link.write_gatt_char(COMMAND_UUID, greeting, response=True)
        if progress_callback is not None:
            progress_callback(SupportEvent.HANDSHAKE)

    async def poll_response(link: BleakClientWithServiceCache, timeout: float) -> bytes | None:
        nonlocal last_polled_response
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            try:
                queued = pairing_replies.get_nowait()
            except asyncio.QueueEmpty:
                try:
                    queued = replies.get_nowait()
                except asyncio.QueueEmpty:
                    queued = b""
            if queued:
                return queued
            if watch.lost.is_set():
                raise _LinkLostError(unusable_reply)
            value = b""
            if response_can_read:
                try:
                    async with asyncio.timeout_at(deadline):
                        value = bytes(await link.read_gatt_char(RESPONSE_UUID))
                except Exception:
                    value = b""
            if value and value != last_polled_response:
                last_polled_response = value
                return value
            await asyncio.sleep(min(0.25, max(0.0, deadline - asyncio.get_running_loop().time())))
        return None

    async def negotiate(link: BleakClientWithServiceCache) -> tuple[int, int]:
        """Greet the controller and agree on a message version."""

        nonlocal unusable_reply
        refusals.clear()
        version = initial_version
        sequence = 1
        attempts = 0
        unreadable_greeting: WeberBluetoothFrameError | None = None
        # Every refusal lowers the version until none is left. MAX_GREETINGS bounds
        # the other attempts, which end in silence or an unusable reply.
        while True:
            if sequence > 1:
                await send_greeting(link, sequence, version)
            sequence += 1
            greeting_deadline = asyncio.get_running_loop().time() + HANDSHAKE_RESPONSE_TIMEOUT
            while reply := await poll_response(
                link, greeting_deadline - asyncio.get_running_loop().time()
            ):
                if reply in refusals:
                    continue
                try:
                    type_value, parsed = _pairing_payload(reply)
                except WeberBluetoothFrameError as exc:
                    # A readable greeting can still arrive in this response window.
                    unreadable_greeting = exc
                    unusable_reply = exc.frame_summary
                except WeberBluetoothTelemetryError:
                    _LOGGER.warning("Ignored unauthenticated telemetry during Weber pairing")
                else:
                    unreadable_greeting = unusable_reply = None
                    break
            else:
                attempts += 1
                # Silence at a lower version may mean that it was accepted.
                accepted = version < initial_version and unreadable_greeting is None
                if accepted or attempts >= MAX_GREETINGS:
                    break
                continue
            if type_value in {0xF1, 0xF2}:
                return version, sequence
            if (refused := _refused_version(reply, parsed)) is not None:
                refusals.add(reply)
                version = _lower_pairing_version(version, refused)
                continue
            attempts += 1
            if version < initial_version or attempts >= MAX_GREETINGS:
                break
        if unreadable_greeting is not None:
            raise unreadable_greeting
        return version, sequence

    # A hub that has just restarted can advertise before its complete GATT
    # table is available through a proxy. Reconnect before asking the user for
    # approval; no pairing request has reached the hub at this point.
    client: BleakClientWithServiceCache | None = None
    try:
        setup_error: Exception | None = None
        for service_attempt in range(3):
            watch = _LinkWatch()
            last_polled_response = b""
            client = watch.bind(
                await _connect(
                    hass,
                    address,
                    max_attempts=3,
                    use_services_cache=False,
                    disconnected_callback=watch,
                    connection_callback=connection_callback,
                    service_list_callback=service_list_callback,
                )
            )
            try:
                # COMMAND and RESPONSE carry the pairing exchange. A built-in
                # controller may omit STATUS, NOTIFICATION and SESSION entirely;
                # their absence does not establish an incomplete service cache.
                command = client.services.get_characteristic(COMMAND_UUID)
                response = client.services.get_characteristic(RESPONSE_UUID)
                if command is None or "write" not in command.properties:
                    raise BleakCharacteristicNotFoundError(COMMAND_UUID)
                if response is None or not {"read", "notify", "indicate"}.intersection(
                    response.properties
                ):
                    raise BleakCharacteristicNotFoundError(RESPONSE_UUID)
                if verify_gatt_family:
                    _verify_gatt_family(client, TransportFamily.SABER)
                response_can_read = "read" in response.properties

                # Each connection owns its queue. Notifications received during
                # failed service setup must not become the next link's greeting.
                replies = asyncio.Queue(maxsize=MAX_PAIRING_NOTIFICATIONS)
                pairing_replies = asyncio.Queue(maxsize=MAX_PAIRING_NOTIFICATIONS)
                notify = _notification_callback(replies, pairing_replies)
                response_subscribed = False

                for uuid in (RESPONSE_UUID, STATUS_UUID, NOTIFICATION_UUID):
                    characteristic = client.services.get_characteristic(uuid)
                    if characteristic is None or not {"notify", "indicate"}.intersection(
                        characteristic.properties
                    ):
                        continue
                    try:
                        async with asyncio.timeout(CONNECTION_TIMEOUT):
                            await client.start_notify(uuid, notify)
                        if uuid == RESPONSE_UUID:
                            response_subscribed = True
                    except BleakCharacteristicNotFoundError:
                        raise
                    except Exception:
                        _LOGGER.debug(
                            "Hub characteristic %s does not notify",
                            uuid,
                            exc_info=True,
                        )
                if not response_can_read and not response_subscribed:
                    raise BleakCharacteristicNotFoundError(RESPONSE_UUID)
                session = client.services.get_characteristic(SESSION_UUID)
                if session is not None and "write" in session.properties:
                    async with asyncio.timeout(CONNECTION_TIMEOUT):
                        await client.write_gatt_char(SESSION_UUID, b"\x01", response=True)
                if progress_callback is not None:
                    progress_callback(SupportEvent.SERVICES)
                # The first command write can expose a stale handle even when
                # discovery returned the complete table. Retry before approval.
                await send_greeting(client, 1, initial_version)
                version, sequence = await negotiate(client)
                # A reply queued before a drop still completes the greeting.
                if watch.lost.is_set():
                    raise _LinkLostError(unusable_reply)
            except (BleakError, TimeoutError, _IncompleteGattServices, _LinkLostError) as exc:
                # A proxy empties its service list when the link drops, so a
                # drop looks like missing services. Trust the link state first.
                if watch.lost.is_set():
                    setup_error = _LinkLostError(unusable_reply)
                elif isinstance(exc, BleakCharacteristicNotFoundError | _IncompleteGattServices):
                    setup_error = exc
                    await _clear_gatt_cache(client)
                else:
                    raise
                await _safe_disconnect(client)
                client = None
                if service_attempt == 2:
                    continue
                _LOGGER.debug(
                    "Weber pairing setup was interrupted; reconnecting (%s/3): %s",
                    service_attempt + 1,
                    setup_error,
                )
                await asyncio.sleep(float(service_attempt + 1))
                continue
            break
        else:
            if isinstance(setup_error, _LinkLostError):
                raise setup_error
            raise WeberBluetoothError(
                "The hub connected, but its Bluetooth services were not ready. "
                "Wake the hub and try pairing again."
            ) from setup_error

        pairing_body = build_pairing_body(
            identity.companion_id,
            identity.public_key,
            display_name,
        )

        async def request_pairing(link: BleakClientWithServiceCache) -> None:
            pairing = build_command_frame(sequence, version, 0x0A, pairing_body)
            async with asyncio.timeout(CONNECTION_TIMEOUT):
                await link.write_gatt_char(COMMAND_UUID, pairing, response=True)

        await request_pairing(client)
        if progress_callback is not None:
            progress_callback(SupportEvent.REQUESTED)
        deadline = asyncio.get_running_loop().time() + confirmation_timeout
        pairing_payload: dict[str, Any] | None = None
        unreadable_reply: WeberBluetoothFrameError | None = None
        while asyncio.get_running_loop().time() < deadline:
            reply = await poll_response(
                client, min(2.0, deadline - asyncio.get_running_loop().time())
            )
            if reply is None:
                continue
            try:
                _type_value, parsed = _pairing_payload(reply)
            except WeberBluetoothFrameError as exc:
                # This frame does not establish a pairing outcome. A usable
                # response can still arrive within the same approval window.
                unreadable_reply = exc
                unusable_reply = exc.frame_summary
                continue
            except WeberBluetoothTelemetryError:
                _LOGGER.warning("Ignored unauthenticated telemetry during Weber pairing")
                continue
            if isinstance(parsed, dict) and parsed.get("kind") == "pairing_response":
                pairing_payload = parsed
                break
            refused = _refused_version(reply, parsed)
            # A refusal can arrive both as a notification and from a read.
            if refused is not None and reply not in refusals:
                refusals.add(reply)
                version = _lower_pairing_version(version, refused)
                sequence += 1
                await request_pairing(client)
        if pairing_payload is None:
            if unreadable_reply is not None:
                raise unreadable_reply
            raise WeberBluetoothError(
                "The hub did not confirm pairing. Wake it, approve the request on its display, and try again."
            )
        if pairing_payload.get("status") != "CONFIRMED":
            raise WeberBluetoothError(
                f"The hub returned {pairing_payload.get('status', 'an unknown result')} for pairing."
            )
        appliance_id = str(pairing_payload.get("appliance_id") or "").replace(":", "")
        if len(appliance_id) != 32:
            raise WeberBluetoothError("The hub returned an invalid appliance identity.")

        if progress_callback is not None:
            progress_callback(SupportEvent.CONFIRMED)
        post_pair = build_command_frame(
            sequence + 1,
            version,
            0x70,
            build_handshake_body(identity.companion_id, secrets.token_bytes(32)),
        )
        try:
            async with asyncio.timeout(CONNECTION_TIMEOUT):
                await client.write_gatt_char(COMMAND_UUID, post_pair, response=True)
            await poll_response(client, 5.0)
        except BleakError, TimeoutError, _LinkLostError:
            # The controller has already confirmed. The cloud check that follows
            # decides whether this pairing works, so do not ask for approval again.
            if not watch.lost.is_set():
                raise
            _LOGGER.debug("The controller disconnected after it confirmed pairing")
        return PairingResult(
            message_version=version,
            appliance_id=appliance_id,
        )
    except (BleakError, TimeoutError) as exc:
        if watch.lost.is_set():
            raise _LinkLostError(unusable_reply) from exc
        if isinstance(exc, TimeoutError):
            raise WeberBluetoothError(
                "A Bluetooth operation timed out during pairing. Wake the hub and try again."
            ) from exc
        if not isinstance(exc, BleakCharacteristicNotFoundError):
            raise
        raise WeberBluetoothError(
            "The hub's Bluetooth services changed during pairing. "
            "Wake the hub and try pairing again."
        ) from exc
    finally:
        # Disconnecting a Bleak client also removes its notification callbacks.
        # Avoid extra GATT stop-notify traffic after a link has already dropped.
        if client is not None:
            await _safe_disconnect(client)
