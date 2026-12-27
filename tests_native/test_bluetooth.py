"""Protocol-level tests for Home Assistant Bluetooth and proxy connections."""

from __future__ import annotations

import asyncio
import weakref
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, Mock, call, patch

import pytest
from bleak.backends import BleakBackend
from bleak.backends.bluezdbus.client import BleakClientBlueZDBus
from bleak.backends.bluezdbus.manager import BlueZManager
from bleak.backends.client import get_platform_client_backend_type
from bleak.backends.device import BLEDevice
from bleak.exc import BleakCharacteristicNotFoundError, BleakError
from bleak_retry_connector import BleakOutOfConnectionSlotsError
from dbus_fast import Message, MessageType, Variant
from habluetooth.wrappers import HaBleakClientWrapper

from custom_components.weber_connect import bluetooth as transport
from custom_components.weber_connect.models import CompanionIdentity
from custom_components.weber_connect.saber_frames import build_command_frame, crc8
from custom_components.weber_connect.support import SupportEvent, SupportJournal
from custom_components.weber_connect.transport_family import SILABS_OTA_SERVICE_UUID

ADDRESS = "AA:BB:CC:DD:EE:FF"
IDENTITY = CompanionIdentity("11" * 16, "33" * 64)


@pytest.fixture(autouse=True)
def clear_advertisement_history() -> object:
    """Isolate Home Assistant's Bluetooth manager and expose cache clearing."""

    with patch.object(transport.bluetooth, "async_clear_advertisement_history") as clear:
        yield clear


def _pairing_required() -> bytes:
    return build_command_frame(1, 10, 0xF1, b"")


def _pairing_confirmed() -> bytes:
    payload = bytes(range(16)) + bytes(range(64)) + b"\x00"
    return build_command_frame(2, 10, 0x85, payload)


def _status() -> bytes:
    return build_command_frame(4, 10, 0x80, b"")


def _appliance_status() -> bytes:
    payload = bytes([1, 1, 64, 2, 1, 1])
    return build_command_frame(3, 10, 0x83, payload)


def test_payload_rejects_bad_length_crc_tail_and_extra_bytes() -> None:
    valid = _status()
    assert transport._payload(valid)[0] == 0x80

    bad_length = bytearray(valid)
    bad_length[4:6] = (len(valid)).to_bytes(2, "little")
    with pytest.raises(transport.WeberBluetoothError, match="transport"):
        transport._payload(bytes(bad_length))

    bad_crc = bytearray(valid)
    bad_crc[-2] ^= 0xFF
    with pytest.raises(transport.WeberBluetoothError, match="corrupted"):
        transport._payload(bytes(bad_crc))

    bad_tail = bytearray(valid)
    bad_tail[-1] = 0
    with pytest.raises(transport.WeberBluetoothError, match="corrupted"):
        transport._payload(bytes(bad_tail))

    with pytest.raises(transport.WeberBluetoothError, match="transport"):
        transport._payload(valid + b"extra")

    envelope_extra = bytearray(valid)
    envelope_extra[4:6] = (int.from_bytes(valid[4:6], "little") + 1).to_bytes(2, "little")
    envelope_extra += b"extra"[:1]
    with pytest.raises(transport.WeberBluetoothError, match="corrupted"):
        transport._payload(bytes(envelope_extra))

    encrypted = bytearray(valid)
    encrypted[7] = 1
    encrypted[-2] = crc8(bytes(encrypted[7:-2]))
    with pytest.raises(transport.WeberBluetoothError, match="encrypted"):
        transport._payload(bytes(encrypted))

    wrong_envelope_type = build_command_frame(1, 10, 0xF1, b"", message_type=1)
    with pytest.raises(transport.WeberBluetoothError, match="corrupted"):
        transport._payload(wrong_envelope_type)


def test_pairing_path_rejects_unauthenticated_status_telemetry() -> None:
    with pytest.raises(transport.WeberBluetoothError, match="unauthenticated"):
        transport._pairing_payload(_status())
    with pytest.raises(transport.WeberBluetoothError, match="unauthenticated"):
        transport._pairing_payload(_appliance_status())


def test_pairing_notification_queue_is_bounded_and_drops_oldest() -> None:
    queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=transport.MAX_PAIRING_NOTIFICATIONS)
    callback = transport._notification_callback(queue)
    for value in range(transport.MAX_PAIRING_NOTIFICATIONS + 2):
        callback(None, bytearray([value]))

    assert queue.qsize() == transport.MAX_PAIRING_NOTIFICATIONS
    assert queue.get_nowait() == bytes([2])


def test_pairing_response_queue_is_bounded_and_separate_from_telemetry() -> None:
    notifications: asyncio.Queue[bytes] = asyncio.Queue(maxsize=transport.MAX_PAIRING_NOTIFICATIONS)
    pairing_replies: asyncio.Queue[bytes] = asyncio.Queue(
        maxsize=transport.MAX_PAIRING_NOTIFICATIONS
    )
    callback = transport._notification_callback(notifications, pairing_replies)
    confirmation = _pairing_confirmed()

    callback(None, bytearray(confirmation))
    for _ in range(transport.MAX_PAIRING_NOTIFICATIONS + 3):
        callback(None, bytearray(_status()))

    assert notifications.qsize() == transport.MAX_PAIRING_NOTIFICATIONS
    assert pairing_replies.qsize() == 1
    assert pairing_replies.get_nowait() == confirmation


@pytest.mark.parametrize(
    ("type_value", "payload"),
    [
        (0x85, bytes(range(16)) + bytes(range(64)) + b"\x00"),
        (0x87, b"\x00\x01\x00"),
        (0xF0, b""),
        (0xF1, b""),
        (0xF2, b""),
    ],
)
def test_all_pairing_reply_types_survive_telemetry_burst(type_value, payload) -> None:
    notifications: asyncio.Queue[bytes] = asyncio.Queue(maxsize=transport.MAX_PAIRING_NOTIFICATIONS)
    pairing_replies: asyncio.Queue[bytes] = asyncio.Queue(
        maxsize=transport.MAX_PAIRING_NOTIFICATIONS
    )
    callback = transport._notification_callback(notifications, pairing_replies)
    reply = build_command_frame(1, 10, type_value, payload)

    callback(None, bytearray(reply))
    for _ in range(transport.MAX_PAIRING_NOTIFICATIONS + 3):
        callback(None, bytearray(_status()))

    assert notifications.qsize() == transport.MAX_PAIRING_NOTIFICATIONS
    assert pairing_replies.qsize() == 1
    assert pairing_replies.get_nowait() == reply


def test_pairing_response_queue_rejects_malformed_and_encrypted_frames() -> None:
    valid = build_command_frame(1, 10, 0xF1, b"")
    bad_crc = bytearray(valid)
    bad_crc[-2] ^= 0xFF
    bad_tail = bytearray(valid)
    bad_tail[-1] = 0
    nonzero_message_count = bytearray(valid)
    nonzero_message_count[7] = 1
    nonzero_message_count[-2] = crc8(bytes(nonzero_message_count[7:-2]))
    encrypted = build_command_frame(1, 10, 0xF1, b"", message_type=1)
    short_confirmation = build_command_frame(1, 10, 0x85, b"")
    malformed = [bad_crc, bad_tail, nonzero_message_count, encrypted, short_confirmation]

    notifications: asyncio.Queue[bytes] = asyncio.Queue(maxsize=transport.MAX_PAIRING_NOTIFICATIONS)
    pairing_replies: asyncio.Queue[bytes] = asyncio.Queue(
        maxsize=transport.MAX_PAIRING_NOTIFICATIONS
    )
    callback = transport._notification_callback(notifications, pairing_replies)
    for frame in malformed:
        callback(None, bytearray(frame))

    assert pairing_replies.empty()
    routed_to_telemetry = []
    while not notifications.empty():
        routed_to_telemetry.append(notifications.get_nowait())
    assert routed_to_telemetry == [bytes(frame) for frame in malformed]


def test_pairing_notification_callback_tolerates_queue_state_races() -> None:
    class QueueRace:
        """Model a consumer changing a bounded queue between callback operations."""

        def __init__(self, *, fail_drop: bool = False, fail_put: bool = False) -> None:
            self.fail_drop = fail_drop
            self.fail_put = fail_put
            self.items: list[bytes] = []

        def full(self) -> bool:
            return True

        def get_nowait(self) -> bytes:
            if self.fail_drop:
                raise asyncio.QueueEmpty
            return self.items.pop(0)

        def put_nowait(self, item: bytes) -> None:
            if self.fail_put:
                raise asyncio.QueueFull
            self.items.append(item)

    emptied = QueueRace(fail_drop=True)
    transport._notification_callback(emptied)(None, bytearray(b"new"))
    assert emptied.items == [b"new"]

    refilled = QueueRace(fail_drop=True, fail_put=True)
    transport._notification_callback(refilled)(None, bytearray(b"new"))
    assert refilled.items == []


class FakeClient:
    """Small connected GATT client with scripted response reads."""

    def __init__(self, responses: list[bytes] | None = None) -> None:
        self.responses = list(responses or [])
        self.callbacks: dict[str, object] = {}
        self.writes: list[tuple[str, bytes, bool]] = []
        self.disconnected = False
        self.is_connected = True
        self.characteristics = {
            uuid: SimpleNamespace(properties=properties)
            for uuid, properties in (
                (transport.COMMAND_UUID, ["write"]),
                (transport.RESPONSE_UUID, ["read", "notify"]),
                (transport.STATUS_UUID, ["read", "notify"]),
                (transport.NOTIFICATION_UUID, ["notify"]),
                (transport.SESSION_UUID, ["write"]),
            )
        }
        self.services = SimpleNamespace(get_characteristic=self.characteristics.get)
        self.clear_cache = AsyncMock(return_value=True)

    async def start_notify(self, uuid: str, callback: object) -> None:
        if uuid not in self.characteristics:
            raise BleakCharacteristicNotFoundError(uuid)
        self.callbacks[uuid] = callback

    async def stop_notify(self, uuid: str) -> None:
        self.callbacks.pop(uuid, None)

    async def read_gatt_char(self, uuid: str) -> bytes:
        if uuid not in self.characteristics:
            raise BleakCharacteristicNotFoundError(uuid)
        return self.responses.pop(0) if self.responses else b""

    async def write_gatt_char(self, uuid: str, data: bytes, response: bool = True) -> None:
        if uuid not in self.characteristics:
            raise BleakCharacteristicNotFoundError(uuid)
        self.writes.append((uuid, bytes(data), response))

    async def disconnect(self) -> None:
        self.disconnected = True
        self.is_connected = False


@pytest.mark.asyncio
async def test_pairing_confirms_and_releases_proxy_connection(
    clear_advertisement_history: object,
) -> None:
    events = []
    connected_sources: list[str | None] = []
    client = FakeClient([_pairing_required(), _pairing_confirmed()])

    async def connect(*_args: object, **kwargs: object) -> FakeClient:
        callback = kwargs.get("connection_callback")
        assert callable(callback)
        callback("legacy-source")
        return client

    with patch.object(transport, "_connect", AsyncMock(side_effect=connect)):
        result = await transport.async_pair(
            SimpleNamespace(),
            ADDRESS,
            IDENTITY,
            confirmation_timeout=0.5,
            progress_callback=events.append,
            connection_callback=connected_sources.append,
        )
    assert events == [
        SupportEvent.SERVICES,
        SupportEvent.HANDSHAKE,
        SupportEvent.REQUESTED,
        SupportEvent.CONFIRMED,
    ]
    assert result.message_version == 11
    assert result.appliance_id == bytes(range(16)).hex()
    assert connected_sources == ["legacy-source"]
    assert client.disconnected
    assert any(uuid == transport.COMMAND_UUID for uuid, _data, _response in client.writes)
    clear_advertisement_history.assert_not_called()  # type: ignore[attr-defined]
    client.clear_cache.assert_not_awaited()


@pytest.mark.asyncio
async def test_silabs_pairing_forwards_connected_source_callback() -> None:
    keys = transport.SiLabsSigningKeys.generate()
    identity = CompanionIdentity(IDENTITY.companion_id, keys.public_key.hex())
    client = FakeClient()
    result = SimpleNamespace(capabilities={"probe_count": 4})
    connected_sources: list[str | None] = []

    async def connect(*_args: object, **kwargs: object) -> FakeClient:
        callback = kwargs.get("connection_callback")
        assert callable(callback)
        callback("silabs-source")
        return client

    with (
        patch.object(transport, "_connect", AsyncMock(side_effect=connect)),
        patch.object(transport, "async_pair_exchange", AsyncMock(return_value=result)),
    ):
        pairing_result = await transport.async_pair_silabs(
            SimpleNamespace(),
            ADDRESS,
            identity,
            keys,
            connection_callback=connected_sources.append,
        )

    assert pairing_result is result
    assert connected_sources == ["silabs-source"]
    assert client.disconnected


@pytest.mark.asyncio
async def test_pairing_ignores_status_frames_without_publishing_them() -> None:
    client = FakeClient([_status(), _pairing_required(), _pairing_confirmed()])
    with patch.object(transport, "_connect", AsyncMock(return_value=client)):
        result = await transport.async_pair(
            SimpleNamespace(),
            ADDRESS,
            IDENTITY,
            confirmation_timeout=0.5,
        )

    assert result.appliance_id == bytes(range(16)).hex()
    assert client.disconnected is True


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [RuntimeError("failed"), asyncio.CancelledError()])
async def test_pairing_releases_connection_when_setup_is_interrupted(
    clear_advertisement_history: object,
    failure: BaseException,
) -> None:
    client = FakeClient()
    client.write_gatt_char = AsyncMock(side_effect=failure)
    with patch.object(transport, "_connect", AsyncMock(return_value=client)):
        with pytest.raises(type(failure)):
            await transport.async_pair(SimpleNamespace(), ADDRESS, IDENTITY)

    assert client.disconnected is True
    clear_advertisement_history.assert_not_called()  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_connect_delegates_route_selection_to_home_assistant() -> None:
    first_device = SimpleNamespace(address=ADDRESS, name="Hub")
    client = FakeClient()
    disconnected = Mock()
    establish = AsyncMock(return_value=client)
    with (
        patch.object(
            transport.bluetooth,
            "async_ble_device_from_address",
            return_value=first_device,
        ) as resolve,
        patch.object(transport, "establish_connection", establish),
    ):
        assert (
            await transport._connect(SimpleNamespace(), ADDRESS, disconnected_callback=disconnected)
            is client
        )
    resolve.assert_called_once()
    assert establish.await_args.args[1] is first_device
    assert establish.await_args.kwargs["disconnected_callback"] is disconnected
    assert establish.await_args.kwargs["use_services_cache"] is True
    assert establish.await_args.kwargs["max_attempts"] == 1
    assert establish.await_args.kwargs["timeout"] == transport.CONNECTION_TIMEOUT


@pytest.mark.asyncio
async def test_connect_reports_the_scanner_that_established_the_link() -> None:
    device = BLEDevice(ADDRESS, "Weber thermometer", {})
    scanner = Mock(source="proxy-source", adapter_idx=None, _clients=weakref.WeakSet())
    scanner.get_discovered_device_advertisement_data.return_value = (
        device,
        SimpleNamespace(rssi=-46),
    )
    manager = Mock(shutdown=False)
    manager.async_scanner_by_source.return_value = scanner
    radio = Mock(return_value=SimpleNamespace(connect=AsyncMock(), is_connected=True))
    route = SimpleNamespace(
        device=device, scanner=scanner, client=radio, backend_name="proxy", source=scanner.source
    )
    watch = transport._LinkWatch()
    observed_sources: list[str | None] = []
    with (
        patch.object(transport.bluetooth, "async_ble_device_from_address", return_value=device),
        patch.object(transport, "BleakClientWithServiceCache", HaBleakClientWrapper),
        patch("habluetooth.wrappers.get_manager", return_value=manager),
        patch("bleak_retry_connector.get_connected_devices", new=AsyncMock(return_value=[])),
        patch.object(
            HaBleakClientWrapper, "_async_get_best_available_backend_and_device", return_value=route
        ),
    ):
        client = await transport._connect(
            SimpleNamespace(),
            ADDRESS,
            disconnected_callback=watch,
            connection_callback=observed_sources.append,
            use_services_cache=False,
        )
    assert observed_sources == ["proxy-source"]
    watch.bind(client)
    assert not watch.lost.is_set()
    radio.call_args.kwargs["disconnected_callback"]()
    assert watch.lost.is_set()


@pytest.mark.asyncio
async def test_route_reporting_failure_does_not_abort_connected_client() -> None:
    client = FakeClient()
    client._connected_scanner = SimpleNamespace(source="proxy-source")
    with (
        patch.object(
            transport.bluetooth,
            "async_ble_device_from_address",
            return_value=SimpleNamespace(address=ADDRESS),
        ),
        patch.object(transport, "establish_connection", AsyncMock(return_value=client)),
    ):
        result = await transport._connect(
            SimpleNamespace(),
            ADDRESS,
            connection_callback=Mock(side_effect=RuntimeError("diagnostics unavailable")),
        )
    assert result is client
    assert client.disconnected is False


@pytest.mark.asyncio
async def test_pairing_allows_additional_connection_attempts() -> None:
    hass = SimpleNamespace()
    identity = transport.generate_identity()
    with patch.object(
        transport,
        "_connect",
        AsyncMock(side_effect=transport.WeberBluetoothError("not reachable")),
    ) as connect:
        with pytest.raises(transport.WeberBluetoothError, match="not reachable"):
            await transport.async_pair(hass, ADDRESS, identity)

    connect.assert_awaited_once_with(
        hass,
        ADDRESS,
        max_attempts=3,
        use_services_cache=False,
        disconnected_callback=ANY,
        connection_callback=None,
        service_list_callback=None,
    )


@pytest.mark.asyncio
async def test_pairing_reconnects_when_restarted_hub_services_are_incomplete(
    clear_advertisement_history: object,
) -> None:
    stale_client = FakeClient()
    stale_client.start_notify = AsyncMock(
        side_effect=BleakCharacteristicNotFoundError(transport.RESPONSE_UUID)
    )
    fresh_client = FakeClient([_pairing_required(), _pairing_confirmed(), _pairing_required()])

    with (
        patch.object(
            transport,
            "_connect",
            AsyncMock(side_effect=[stale_client, fresh_client]),
        ) as connect,
        patch.object(transport.asyncio, "sleep", AsyncMock()) as sleep,
    ):
        result = await transport.async_pair(
            SimpleNamespace(),
            ADDRESS,
            IDENTITY,
            confirmation_timeout=0.5,
        )

    assert result.appliance_id == bytes(range(16)).hex()
    assert connect.await_count == 2
    assert stale_client.disconnected is True
    sleep.assert_awaited_once_with(1.0)
    stale_client.clear_cache.assert_awaited_once()
    clear_advertisement_history.assert_not_called()  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_pairing_explains_services_that_never_become_ready() -> None:
    clients = [FakeClient() for _ in range(3)]
    for client in clients:
        client.start_notify = AsyncMock(
            side_effect=BleakCharacteristicNotFoundError(transport.RESPONSE_UUID)
        )

    with (
        patch.object(transport, "_connect", AsyncMock(side_effect=clients)) as connect,
        patch.object(transport.asyncio, "sleep", AsyncMock()) as sleep,
    ):
        with pytest.raises(transport.WeberBluetoothError, match="services were not ready") as error:
            await transport.async_pair(SimpleNamespace(), ADDRESS, IDENTITY)

    assert all(client.disconnected for client in clients)
    assert all(client.clear_cache.await_count == 1 for client in clients)
    assert connect.await_count == 3
    assert sleep.await_args_list == [call(1.0), call(2.0)]
    assert error.value.__cause__ is clients[-1].start_notify.side_effect


@pytest.mark.parametrize(
    "optional_channels",
    [[], [transport.STATUS_UUID], [transport.NOTIFICATION_UUID], [transport.SESSION_UUID]],
)
async def test_pairing_uses_only_the_controllers_advertised_channels(
    pairing_clock, clear_advertisement_history, optional_channels
):
    """The reported Genesis table omits NOTIFICATION and SESSION, not pairing."""
    client = FakeClient([_pairing_required(), _pairing_confirmed()])
    for uuid in (transport.STATUS_UUID, transport.NOTIFICATION_UUID, transport.SESSION_UUID):
        if uuid not in optional_channels:
            del client.characteristics[uuid]
    with patch.object(transport, "_connect", AsyncMock(return_value=client)) as connect:
        result = await transport.async_pair(SimpleNamespace(), ADDRESS, IDENTITY)
    assert result.appliance_id == bytes(range(16)).hex()
    connect.assert_awaited_once()
    assert set(client.callbacks) == {transport.RESPONSE_UUID} | (
        set(optional_channels) - {transport.SESSION_UUID}
    )
    assert any(uuid == transport.SESSION_UUID for uuid, _, _ in client.writes) == (
        transport.SESSION_UUID in optional_channels
    )
    client.clear_cache.assert_not_awaited()
    clear_advertisement_history.assert_not_called()
    assert client.disconnected


async def test_pairing_skips_subscriptions_on_read_only_characteristics(pairing_clock):
    client = FakeClient([_pairing_required(), _pairing_confirmed()])
    for uuid in (transport.RESPONSE_UUID, transport.STATUS_UUID, transport.NOTIFICATION_UUID):
        client.characteristics[uuid].properties = ["read"]
    client.start_notify = AsyncMock(side_effect=AssertionError("Read-only channel"))
    with patch.object(transport, "_connect", AsyncMock(return_value=client)):
        result = await transport.async_pair(SimpleNamespace(), ADDRESS, IDENTITY)
    assert result.appliance_id == bytes(range(16)).hex()
    client.start_notify.assert_not_awaited()


async def test_pairing_skips_read_only_optional_session(pairing_clock):
    client = FakeClient([_pairing_required(), _pairing_confirmed()])
    client.characteristics[transport.SESSION_UUID].properties = ["read"]
    with patch.object(transport, "_connect", AsyncMock(return_value=client)):
        result = await transport.async_pair(SimpleNamespace(), ADDRESS, IDENTITY)
    assert result.appliance_id == bytes(range(16)).hex()
    assert all(uuid != transport.SESSION_UUID for uuid, _, _ in client.writes)


@pytest.mark.parametrize(
    ("uuid", "properties"),
    [
        (transport.COMMAND_UUID, ["read"]),
        (transport.RESPONSE_UUID, ["write"]),
    ],
)
async def test_pairing_refreshes_unusable_required_characteristics(pairing_clock, uuid, properties):
    stale = [FakeClient() for _ in range(3)]
    for client in stale:
        client.characteristics[uuid].properties = properties
    with (
        patch.object(transport, "_connect", AsyncMock(side_effect=stale)) as connect,
        patch.object(transport.asyncio, "sleep", AsyncMock()),
    ):
        with pytest.raises(transport.WeberBluetoothError, match="services were not ready"):
            await transport.async_pair(SimpleNamespace(), ADDRESS, IDENTITY)
    assert connect.await_count == 3
    assert all(client.clear_cache.await_count == 1 and client.disconnected for client in stale)


async def test_pairing_uses_notify_only_response_without_reading(pairing_clock):
    client = FakeClient()
    client.characteristics[transport.RESPONSE_UUID].properties = ["notify"]
    client.read_gatt_char = AsyncMock(side_effect=AssertionError("response is not readable"))
    original_write = client.write_gatt_char

    async def write(uuid, data, response=True):
        await original_write(uuid, data, response)
        if uuid == transport.COMMAND_UUID:
            reply = _pairing_required() if len(client.writes) == 2 else _pairing_confirmed()
            client.callbacks[transport.RESPONSE_UUID](None, bytearray(reply))

    client.write_gatt_char = write
    with patch.object(transport, "_connect", AsyncMock(return_value=client)):
        result = await transport.async_pair(SimpleNamespace(), ADDRESS, IDENTITY)
    assert result.appliance_id == bytes(range(16)).hex()
    client.read_gatt_char.assert_not_awaited()


async def test_pairing_notify_only_silence_never_attempts_a_read(pairing_clock):
    client = FakeClient()
    client.characteristics[transport.RESPONSE_UUID].properties = ["notify"]
    client.read_gatt_char = AsyncMock(side_effect=AssertionError("response is not readable"))
    with patch.object(transport, "_connect", AsyncMock(return_value=client)):
        with pytest.raises(transport.WeberBluetoothError, match="did not confirm"):
            await transport.async_pair(SimpleNamespace(), ADDRESS, IDENTITY, confirmation_timeout=1)
    client.read_gatt_char.assert_not_awaited()
    assert client.disconnected


async def test_pairing_retries_when_notify_only_response_subscription_fails(pairing_clock):
    stale = [FakeClient() for _ in range(3)]
    for client in stale:
        client.characteristics[transport.RESPONSE_UUID].properties = ["notify"]
        client.start_notify = AsyncMock(side_effect=BleakError("subscription failed"))
    with (
        patch.object(transport, "_connect", AsyncMock(side_effect=stale)),
        patch.object(transport.asyncio, "sleep", AsyncMock()),
    ):
        with pytest.raises(transport.WeberBluetoothError, match="services were not ready"):
            await transport.async_pair(SimpleNamespace(), ADDRESS, IDENTITY)
    assert all(client.clear_cache.await_count == 1 and client.disconnected for client in stale)


@pytest.mark.parametrize("missing", [transport.COMMAND_UUID, transport.RESPONSE_UUID])
async def test_pairing_refreshes_gatt_without_losing_a_slow_advertising_device(
    pairing_clock, clear_advertisement_history, missing
):
    """Reconnect must work even if no new advertisement arrives between links."""
    stale = FakeClient()
    del stale.characteristics[missing]
    fresh = FakeClient([_pairing_required(), _pairing_confirmed()])
    device = SimpleNamespace(address=ADDRESS)
    resolve = Mock(return_value=device)
    clear_advertisement_history.side_effect = lambda *_: setattr(resolve, "return_value", None)
    with (
        patch.object(transport.bluetooth, "async_ble_device_from_address", resolve),
        patch.object(
            transport, "establish_connection", AsyncMock(side_effect=[stale, fresh])
        ) as establish,
    ):
        result = await transport.async_pair(SimpleNamespace(), ADDRESS, IDENTITY)
    assert result.appliance_id == bytes(range(16)).hex()
    assert establish.await_count == 2
    assert all(
        attempt.args[0] is transport.BleakClientWithServiceCache
        and attempt.kwargs["use_services_cache"] is False
        for attempt in establish.await_args_list
    )
    assert not stale.writes  # No greeting or physical approval on the incomplete link.
    stale.clear_cache.assert_awaited_once()
    clear_advertisement_history.assert_not_called()
    assert stale.disconnected and fresh.disconnected


def _set_appliance_table(client: FakeClient, *, silabs: bool = False) -> None:
    client.services.services = {
        1: SimpleNamespace(
            uuid=transport.APPLIANCE_SERVICE_UUID,
            characteristics=[
                SimpleNamespace(uuid=uuid, properties=characteristic.properties)
                for uuid, characteristic in client.characteristics.items()
            ],
        )
    }
    if silabs:
        client.services.services[1].characteristics = [
            characteristic
            for characteristic in client.services.services[1].characteristics
            if characteristic.uuid in (transport.COMMAND_UUID, transport.RESPONSE_UUID)
        ]
        client.services.services[2] = SimpleNamespace(
            uuid=SILABS_OTA_SERVICE_UUID, characteristics=[]
        )


@pytest.mark.parametrize(
    "operation", ["qualification", "empty_qualification", "saber", "silabs", "silabs_unavailable"]
)
async def test_strict_pairing_refreshes_partial_service_table(pairing_clock, operation):
    silabs = operation.startswith("silabs")
    stale = FakeClient()
    del stale.characteristics[transport.RESPONSE_UUID]
    _set_appliance_table(stale, silabs=silabs)
    if operation == "empty_qualification":
        stale.services.services.clear()
    fresh = FakeClient([_pairing_required(), _pairing_confirmed()])
    if operation == "silabs_unavailable":
        del fresh.characteristics[transport.COMMAND_UUID]
    _set_appliance_table(fresh, silabs=silabs)

    with (
        patch.object(transport, "_connect", AsyncMock(side_effect=[stale, fresh])) as connect,
        patch.object(transport, "async_pair_exchange", AsyncMock()) as exchange,
    ):
        hass = SimpleNamespace()
        if operation in {"qualification", "empty_qualification"}:
            evidence = transport.TransportEvidence(
                transport.TransportFamily.UNKNOWN,
                transport.Qualification.NEEDS_GATT,
                verify_gatt_family=True,
            )
            result = await transport.async_qualify_gatt(hass, ADDRESS, evidence)
            assert result.family is transport.TransportFamily.SABER
            assert not fresh.callbacks and not fresh.writes
        elif operation == "saber":
            result = await transport.async_pair(hass, ADDRESS, IDENTITY, verify_gatt_family=True)
            assert result.appliance_id == bytes(range(16)).hex()
        else:
            keys = transport.SiLabsSigningKeys.generate()
            identity = CompanionIdentity(IDENTITY.companion_id, keys.public_key.hex())
            if operation == "silabs_unavailable":
                with pytest.raises(transport.WeberBluetoothError, match="services were not ready"):
                    await transport.async_pair_silabs(
                        hass, ADDRESS, identity, keys, verify_gatt_family=True
                    )
                exchange.assert_not_awaited()
                assert not fresh.callbacks and not fresh.writes
            else:
                assert (
                    await transport.async_pair_silabs(
                        hass, ADDRESS, identity, keys, verify_gatt_family=True
                    )
                    is exchange.return_value
                )
                exchange.assert_awaited_once()
            assert (
                connect.await_args_list[0].kwargs["disconnected_callback"]
                is not (connect.await_args_list[1].kwargs["disconnected_callback"])
            )

    assert connect.await_count == 2
    assert not stale.callbacks and not stale.writes
    stale.clear_cache.assert_awaited_once()
    fresh.clear_cache.assert_not_awaited()
    assert stale.disconnected and fresh.disconnected


@pytest.mark.parametrize("failure", [BleakError("cache unavailable"), asyncio.CancelledError()])
async def test_pairing_releases_client_when_gatt_cache_clear_fails(pairing_clock, failure):
    stale = FakeClient()
    del stale.characteristics[transport.COMMAND_UUID]
    stale.clear_cache.side_effect = failure
    fresh = FakeClient([_pairing_required(), _pairing_confirmed()])
    with patch.object(transport, "_connect", AsyncMock(side_effect=[stale, fresh])) as connect:
        if isinstance(failure, asyncio.CancelledError):
            with pytest.raises(asyncio.CancelledError):
                await transport.async_pair(SimpleNamespace(), ADDRESS, IDENTITY)
            assert connect.await_count == 1
        else:
            assert (await transport.async_pair(SimpleNamespace(), ADDRESS, IDENTITY)).appliance_id
            assert fresh.disconnected
    assert stale.disconnected


async def test_pairing_does_not_reuse_notifications_from_failed_service_setup(pairing_clock):
    stale = FakeClient()
    original_notify = stale.start_notify

    async def subscribe(uuid, callback):
        await original_notify(uuid, callback)
        callback(None, bytearray(b"not a transport frame"))
        if uuid == transport.STATUS_UUID:
            raise BleakCharacteristicNotFoundError(uuid)

    stale.start_notify = subscribe
    fresh = FakeClient([_pairing_required(), _pairing_confirmed()])
    with patch.object(transport, "_connect", AsyncMock(side_effect=[stale, fresh])):
        result = await transport.async_pair(SimpleNamespace(), ADDRESS, IDENTITY)
    assert result.appliance_id == bytes(range(16)).hex()
    assert stale.disconnected and fresh.disconnected


async def test_pairing_confirmation_survives_telemetry_flood_on_actual_connection(pairing_clock):
    client = FakeClient()
    original_write = client.write_gatt_char
    commands = 0

    async def write(uuid, data, response=True):
        nonlocal commands
        await original_write(uuid, data, response)
        if uuid != transport.COMMAND_UUID:
            return
        commands += 1
        callback = client.callbacks[transport.RESPONSE_UUID]
        if commands <= 2:
            frame = _pairing_required() if commands == 1 else _pairing_confirmed()
            callback(None, bytearray(frame))
            for _ in range(1000):
                callback(None, bytearray(_status()))

    client.write_gatt_char = write
    with patch.object(transport, "_connect", AsyncMock(return_value=client)):
        result = await transport.async_pair(SimpleNamespace(), ADDRESS, IDENTITY)
    assert result.appliance_id == bytes(range(16)).hex()
    assert client.disconnected


@pytest.mark.asyncio
async def test_connect_normalizes_busy_proxy_slots() -> None:
    device = SimpleNamespace(address=ADDRESS, name="Hub via proxy")
    with (
        patch.object(
            transport.bluetooth,
            "async_ble_device_from_address",
            return_value=device,
        ),
        patch.object(
            transport,
            "establish_connection",
            AsyncMock(side_effect=BleakOutOfConnectionSlotsError(ADDRESS)),
        ),
    ):
        with pytest.raises(transport.WeberBluetoothError, match="slot"):
            await transport._connect(SimpleNamespace(), ADDRESS)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("seen", "advice"),
    [(True, "Free a connection"), (False, "Wake the hub, bring it closer")],
)
async def test_connect_says_what_to_do_without_naming_an_adapter_or_proxy(seen, advice) -> None:
    private = "Upstairs Bedroom Proxy (11:22:33:44:55:66)"
    with (
        patch.object(transport.bluetooth, "async_ble_device_from_address", return_value=None),
        patch.object(
            transport.bluetooth,
            "async_address_reachability_diagnostics",
            return_value=f"{private} last saw it five minutes ago.",
        ),
        patch.object(transport.bluetooth, "async_address_present", return_value=seen) as present,
        patch.object(
            transport.bluetooth,
            "async_process_advertisements",
            AsyncMock(side_effect=TimeoutError),
        ) as wait,
        pytest.raises(transport.WeberBluetoothError, match="hub is not reachable") as caught,
    ):
        await transport._connect(SimpleNamespace(), ADDRESS)

    assert advice in str(caught.value)
    assert "No pairing request was sent." in str(caught.value)
    assert not any(text in str(caught.value) for text in (private, "Proxy", "11:22", ADDRESS))
    # A passive adapter counts as seeing it, so its result can't be a connectable one.
    present.assert_called_once_with(ANY, ADDRESS, connectable=False)
    assert wait.await_args.args[-1] == transport.ADVERTISEMENT_WAIT_SECONDS


@pytest.mark.parametrize("reconnecting", [False, True])
@pytest.mark.parametrize(
    ("failure", "shown"),
    [
        (ValueError("Upstairs Bedroom Proxy"), "The SiLabs exchange used an invalid value, so "),
        (transport.SiLabsFrameError("The frame was too short."), "The frame was too short."),
        (transport.SiLabsSecurityError("The proof failed."), "The proof failed."),
    ],
)
async def test_silabs_errors_show_only_this_integrations_own_text(reconnecting, failure, shown):
    client = FakeClient()
    exchange = "async_resume_exchange" if reconnecting else "async_pair_exchange"
    keys = transport.SiLabsSigningKeys.generate()
    identity = CompanionIdentity(IDENTITY.companion_id, keys.public_key.hex())
    with (
        patch.object(transport, "_connect", AsyncMock(return_value=client)),
        patch.object(transport, exchange, AsyncMock(side_effect=failure)),
        patch.object(transport, "PairingKeyStore", return_value=Mock(async_load=AsyncMock())),
        pytest.raises(transport.WeberBluetoothError) as caught,
    ):
        if reconnecting:
            await transport.async_reconnect_silabs(SimpleNamespace(), ADDRESS, "ref", "id")
        else:
            await transport.async_pair_silabs(SimpleNamespace(), ADDRESS, identity, keys)
    assert str(caught.value).startswith(shown)
    assert "Upstairs" not in str(caught.value)
    assert client.disconnected


@pytest.mark.asyncio
async def test_connect_waits_for_a_hub_that_starts_advertising() -> None:
    device = SimpleNamespace(address=ADDRESS, name="Hub")
    client = FakeClient()
    routes = [None, None, device, device]

    async def advertise(_hass, callback, matcher, mode, _timeout) -> None:
        assert matcher == {"address": ADDRESS, "connectable": True}
        assert mode is transport.bluetooth.BluetoothScanningMode.ACTIVE
        # An advertisement without a connectable route must not end the wait.
        assert callback(SimpleNamespace()) is False
        assert callback(SimpleNamespace()) is True

    with (
        patch.object(
            transport.bluetooth,
            "async_ble_device_from_address",
            side_effect=lambda *_args, **_kwargs: routes.pop(0),
        ),
        patch.object(transport.bluetooth, "async_process_advertisements", advertise),
        patch.object(transport, "establish_connection", AsyncMock(return_value=client)) as connect,
    ):
        assert await transport._connect(SimpleNamespace(), ADDRESS) is client
    assert connect.await_args.args[1] is device


@pytest.mark.asyncio
async def test_connect_normalizes_transport_errors_and_safe_disconnect() -> None:
    device = SimpleNamespace(address=ADDRESS, name="Hub")
    with (
        patch.object(
            transport.bluetooth,
            "async_ble_device_from_address",
            return_value=device,
        ),
        patch.object(
            transport,
            "establish_connection",
            AsyncMock(side_effect=BleakError("radio unavailable")),
        ),
    ):
        with pytest.raises(transport.WeberBluetoothError, match="could not be established"):
            await transport._connect(SimpleNamespace(), ADDRESS)

    client = FakeClient()
    client.disconnect = AsyncMock(side_effect=RuntimeError("already gone"))
    await transport._safe_disconnect(client)


@pytest.fixture
async def pairing_clock():
    """Advance protocol deadlines without waiting on wall-clock Bluetooth timeouts."""
    clock = SimpleNamespace(now=0.0)
    real_loop = asyncio.get_running_loop()

    async def advance(delay):
        clock.now += delay

    with (
        patch.object(real_loop, "time", side_effect=lambda: clock.now),
        patch.object(transport.asyncio, "sleep", side_effect=advance),
    ):
        yield clock


async def test_pairing_polls_when_notifications_are_unavailable(pairing_clock):
    client = FakeClient([_pairing_required(), _pairing_confirmed()])
    client.start_notify = AsyncMock(side_effect=BleakError("notifications unavailable"))
    with patch.object(transport, "_connect", AsyncMock(return_value=client)):
        result = await transport.async_pair(SimpleNamespace(), ADDRESS, IDENTITY)
    assert result.appliance_id == bytes(range(16)).hex()
    assert client.disconnected


async def test_pairing_notification_queue_preserves_confirmation_over_telemetry(pairing_clock):
    client = FakeClient()
    original_write = client.write_gatt_char
    commands = 0

    async def write(uuid, data, response=True):
        nonlocal commands
        await original_write(uuid, data, response)
        if uuid != transport.COMMAND_UUID:
            return
        commands += 1
        callback = client.callbacks[transport.RESPONSE_UUID]
        if commands == 1:
            callback(None, bytearray(_pairing_required()))
        elif commands == 2:
            frames = [
                _pairing_required(),
                _pairing_confirmed(),
                *([_status()] * (transport.MAX_PAIRING_NOTIFICATIONS + 3)),
            ]
            for frame in frames:
                callback(None, bytearray(frame))

    client.write_gatt_char = write
    with patch.object(transport, "_connect", AsyncMock(return_value=client)):
        result = await transport.async_pair(SimpleNamespace(), ADDRESS, IDENTITY)
    assert result.appliance_id == bytes(range(16)).hex()
    assert client.disconnected


async def test_pairing_notification_queue_preserves_handshake_error_over_telemetry(
    pairing_clock,
):
    client = FakeClient()
    original_write = client.write_gatt_char
    commands = 0

    async def write(uuid, data, response=True):
        nonlocal commands
        await original_write(uuid, data, response)
        if uuid != transport.COMMAND_UUID:
            return
        commands += 1
        callback = client.callbacks[transport.RESPONSE_UUID]
        if commands == 1:
            callback(None, bytearray(build_command_frame(1, 10, 0x87, b"\x00\x01\x00")))
            for _ in range(transport.MAX_PAIRING_NOTIFICATIONS + 3):
                callback(None, bytearray(_status()))
        elif commands == 2:
            callback(None, bytearray(_pairing_required()))
        elif commands == 3:
            callback(None, bytearray(_pairing_confirmed()))

    client.write_gatt_char = write
    with patch.object(transport, "_connect", AsyncMock(return_value=client)):
        result = await transport.async_pair(SimpleNamespace(), ADDRESS, IDENTITY)

    assert result.message_version == 10
    assert result.appliance_id == bytes(range(16)).hex()
    versions = [
        transport._decoded(data)["envelope"]["body_plain_candidate"]["message_version"]
        for uuid, data, _response in client.writes
        if uuid == transport.COMMAND_UUID
    ]
    assert versions == [11, 10, 10, 10]
    assert client.disconnected


async def test_pairing_ignores_telemetry_before_confirmation(pairing_clock):
    client = FakeClient()
    original_write = client.write_gatt_char
    commands = 0

    async def write(uuid, data, response=True):
        nonlocal commands
        await original_write(uuid, data, response)
        if uuid != transport.COMMAND_UUID:
            return
        commands += 1
        callback = client.callbacks[transport.RESPONSE_UUID]
        if commands == 1:
            callback(None, bytearray(_pairing_required()))
        elif commands == 2:
            callback(None, bytearray(_status()))
            client.responses.extend(
                [
                    build_command_frame(3, 10, 0x87, b"\x00\x01\x00"),
                    _pairing_confirmed(),
                ]
            )

    client.write_gatt_char = write
    with patch.object(transport, "_connect", AsyncMock(return_value=client)):
        result = await transport.async_pair(SimpleNamespace(), ADDRESS, IDENTITY)
    assert result.appliance_id == bytes(range(16)).hex()
    assert client.disconnected


def _opaque_saber_greeting() -> bytes:
    # This has the same envelope shape as the unreadable reply seen on the Hub.
    opaque = bytearray(build_command_frame(8, 11, 0x83, bytes(132)))
    opaque[7] = 1
    opaque[8] = 1
    opaque[-2] = crc8(bytes(opaque[7:-2]))
    return bytes(opaque)


async def test_decoded_version_reply_supersedes_earlier_opaque_greeting(pairing_clock):
    corrected = build_command_frame(1, 10, 0x87, b"\x00\x01\x00")
    client = FakeClient([_opaque_saber_greeting(), corrected])

    def device_confirmation(event):
        if event == SupportEvent.REQUESTED:
            client.responses.append(_pairing_confirmed())

    with patch.object(transport, "_connect", AsyncMock(return_value=client)):
        result = await transport.async_pair(
            SimpleNamespace(), ADDRESS, IDENTITY, progress_callback=device_confirmation
        )
    assert result.message_version == 10
    assert result.appliance_id == bytes(range(16)).hex()
    assert client.disconnected


@pytest.mark.parametrize("usable_greeting", [True, False])
async def test_saber_greeting_waits_for_reply_after_opaque_frame(pairing_clock, usable_greeting):
    responses = [_opaque_saber_greeting()]
    if usable_greeting:
        responses.extend([_pairing_required(), _pairing_confirmed()])
    client = FakeClient(responses)
    events = []

    async def pair():
        return await transport.async_pair(
            SimpleNamespace(), ADDRESS, IDENTITY, progress_callback=events.append
        )

    with patch.object(transport, "_connect", AsyncMock(return_value=client)):
        if usable_greeting:
            assert (await pair()).appliance_id == bytes(range(16)).hex()
            assert events.count(SupportEvent.HANDSHAKE) == 1
            assert events.count(SupportEvent.REQUESTED) == 1
            assert SupportEvent.CONFIRMED in events
        else:
            with pytest.raises(transport.WeberBluetoothFrameError, match="unsupported encrypted"):
                await pair()
            assert events.count(SupportEvent.HANDSHAKE) == 3
            assert SupportEvent.REQUESTED not in events
    assert client.disconnected


@pytest.mark.parametrize("confirm", [True, False])
async def test_saber_pairing_waits_for_confirmation_after_opaque_frame(pairing_clock, confirm):
    opaque = bytearray(_pairing_confirmed())
    opaque[7] = 1  # A valid envelope whose body is unavailable to the plaintext decoder.
    opaque[-2] = crc8(bytes(opaque[7:-2]))
    responses = [_pairing_required(), bytes(opaque)]
    if confirm:
        responses.append(_pairing_confirmed())
    client = FakeClient(responses)
    events = []

    async def pair():
        return await transport.async_pair(
            SimpleNamespace(),
            ADDRESS,
            IDENTITY,
            confirmation_timeout=3,
            progress_callback=events.append,
        )

    with patch.object(transport, "_connect", AsyncMock(return_value=client)):
        if confirm:
            assert (await pair()).appliance_id == bytes(range(16)).hex()
            assert SupportEvent.CONFIRMED in events
        else:
            started = asyncio.get_running_loop().time()
            with pytest.raises(transport.WeberBluetoothFrameError, match="unsupported encrypted"):
                await pair()
            assert asyncio.get_running_loop().time() - started >= 3
            assert SupportEvent.CONFIRMED not in events
    assert client.disconnected


async def test_pairing_retries_silent_handshake_and_times_out_confirmation(pairing_clock):
    client = FakeClient()
    client.read_gatt_char = AsyncMock(side_effect=BleakError("read unavailable"))
    with patch.object(transport, "_connect", AsyncMock(return_value=client)):
        with pytest.raises(transport.WeberBluetoothError, match="did not confirm"):
            await transport.async_pair(SimpleNamespace(), ADDRESS, IDENTITY, confirmation_timeout=3)
    assert len([write for write in client.writes if write[0] == transport.COMMAND_UUID]) == 4
    assert client.disconnected


async def test_pairing_deadline_cancels_a_stalled_response_read():
    client = FakeClient()
    read_cancelled = asyncio.Event()

    async def stalled_read(_uuid):
        try:
            await asyncio.Future()
        finally:
            read_cancelled.set()

    client.read_gatt_char = stalled_read
    with (
        patch.object(transport, "_connect", AsyncMock(return_value=client)),
        patch.object(transport, "HANDSHAKE_RESPONSE_TIMEOUT", 0.01),
    ):
        with pytest.raises(transport.WeberBluetoothError, match="did not confirm"):
            await asyncio.wait_for(
                transport.async_pair(
                    SimpleNamespace(), ADDRESS, IDENTITY, confirmation_timeout=0.02
                ),
                timeout=0.2,
            )
    assert read_cancelled.is_set()
    assert client.disconnected


async def test_pairing_bounds_a_stalled_command_write():
    client = FakeClient()
    del client.characteristics[transport.SESSION_UUID]

    async def stalled_write(*_args, **_kwargs):
        await asyncio.Future()

    client.write_gatt_char = stalled_write
    with (
        patch.object(transport, "_connect", AsyncMock(return_value=client)),
        patch.object(transport, "CONNECTION_TIMEOUT", 0.01),
    ):
        with pytest.raises(transport.WeberBluetoothError, match="timed out"):
            await asyncio.wait_for(transport.async_pair(SimpleNamespace(), ADDRESS, IDENTITY), 0.2)
    assert client.disconnected


async def test_pairing_does_not_reuse_stale_polled_response(pairing_clock):
    client = FakeClient()
    client.read_gatt_char = AsyncMock(return_value=_pairing_required())
    with patch.object(transport, "_connect", AsyncMock(return_value=client)):
        with pytest.raises(transport.WeberBluetoothError, match="did not confirm"):
            await transport.async_pair(SimpleNamespace(), ADDRESS, IDENTITY, confirmation_timeout=3)
    assert client.disconnected


@pytest.mark.parametrize("status", [1, 255])
async def test_pairing_reports_rejected_and_unknown_status(pairing_clock, status):
    rejected = build_command_frame(
        2, 10, 0x85, bytes(range(16)) + bytes(range(64)) + bytes([status])
    )
    client = FakeClient([_pairing_required(), rejected])
    with patch.object(transport, "_connect", AsyncMock(return_value=client)):
        with pytest.raises(transport.WeberBluetoothError, match="for pairing"):
            await transport.async_pair(SimpleNamespace(), ADDRESS, IDENTITY)
    assert client.disconnected


async def test_pairing_uses_negotiated_version_for_later_commands(pairing_clock):
    error = build_command_frame(1, 10, 0x87, b"\x00\x01\x00")
    client = FakeClient([error, _pairing_required(), _pairing_confirmed()])
    with patch.object(transport, "_connect", AsyncMock(return_value=client)):
        result = await transport.async_pair(SimpleNamespace(), ADDRESS, IDENTITY)
    assert result.message_version == 10
    frames = [
        transport._decoded(data)
        for uuid, data, _ in client.writes
        if uuid == transport.COMMAND_UUID
    ]
    assert [frame["envelope"]["body_plain_candidate"]["message_version"] for frame in frames] == [
        11,
        10,
        10,
        10,
    ]


async def test_pairing_request_is_sent_again_in_the_version_the_hub_reports(pairing_clock):
    refusal = build_command_frame(2, 9, 0x87, b"\x00\x01\x00")
    client = FakeClient([_pairing_required()])
    original_write = client.write_gatt_char

    async def write(uuid, data, response=True):
        await original_write(uuid, data, response)
        requests = [d for u, d, _ in client.writes if u == transport.COMMAND_UUID and d[13] == 0x0A]
        if uuid == transport.COMMAND_UUID and data[13] == 0x0A:
            client.responses.append(refusal if len(requests) == 1 else _pairing_confirmed())

    client.write_gatt_char = write
    with patch.object(transport, "_connect", AsyncMock(return_value=client)):
        result = await transport.async_pair(SimpleNamespace(), ADDRESS, IDENTITY)
    assert result.message_version == 9
    bodies = [
        transport._decoded(data)["envelope"]["body_plain_candidate"]
        for uuid, data, _ in client.writes
        if uuid == transport.COMMAND_UUID
    ]
    assert [(body["type_value"], body["message_version"]) for body in bodies] == [
        (0x70, 11),
        (0x0A, 11),
        (0x0A, 9),
        (0x70, 9),
    ]


def _refusing_hub(refusals: list[bytes]) -> FakeClient:
    """A hub that refuses pairing requests in turn, then confirms the next one."""

    client = FakeClient([_pairing_required()])
    original_write = client.write_gatt_char

    async def write(uuid, data, response=True):
        await original_write(uuid, data, response)
        if uuid == transport.COMMAND_UUID and data[13] == 0x0A:
            client.responses.append(refusals.pop(0) if refusals else _pairing_confirmed())

    client.write_gatt_char = write
    return client


def _requested_versions(client: FakeClient) -> list[int]:
    return [
        transport._decoded(data)["envelope"]["body_plain_candidate"]["message_version"]
        for uuid, data, _ in client.writes
        if uuid == transport.COMMAND_UUID and data[13] == 0x0A
    ]


@pytest.mark.parametrize("named", [4, 11, 12])
async def test_pairing_steps_down_when_the_refusal_names_no_usable_version(pairing_clock, named):
    client = _refusing_hub([build_command_frame(2, named, 0x87, b"\x00\x01\x00")])
    with patch.object(transport, "_connect", AsyncMock(return_value=client)):
        result = await transport.async_pair(SimpleNamespace(), ADDRESS, IDENTITY)
    assert result.message_version == 10
    assert _requested_versions(client) == [11, 10]


async def test_a_refusal_delivered_twice_lowers_the_version_once(pairing_clock):
    refusal = build_command_frame(2, 9, 0x87, b"\x00\x01\x00")
    client = _refusing_hub([refusal])
    original_write = client.write_gatt_char

    async def write(uuid, data, response=True):
        await original_write(uuid, data, response)
        if _requested_versions(client) == [11] and data[13] == 0x0A:
            client.callbacks[transport.RESPONSE_UUID](None, bytearray(refusal))

    client.write_gatt_char = write
    with patch.object(transport, "_connect", AsyncMock(return_value=client)):
        await transport.async_pair(SimpleNamespace(), ADDRESS, IDENTITY)
    assert _requested_versions(client) == [11, 9]


async def test_pairing_stops_when_the_hub_refuses_every_version(pairing_clock):
    client = _refusing_hub(
        [build_command_frame(2 + step, 12, 0x87, b"\x00\x01\x00") for step in range(7)]
    )
    with (
        patch.object(transport, "_connect", AsyncMock(return_value=client)),
        pytest.raises(transport.WeberBluetoothError, match="refused every message version"),
    ):
        await transport.async_pair(SimpleNamespace(), ADDRESS, IDENTITY)
    assert _requested_versions(client) == [11, 10, 9, 8, 7, 6, 5]


def _damaged_saber_greeting() -> bytes:
    damaged = bytearray(_pairing_required())
    damaged[-2] ^= 0xFF
    return bytes(damaged)


@pytest.mark.parametrize("unreadable", [_opaque_saber_greeting, _damaged_saber_greeting])
@pytest.mark.parametrize("readable_at", [3, 4, None])
async def test_an_unreadable_reply_at_a_lower_version_uses_the_remaining_greetings(
    pairing_clock, unreadable, readable_at
):
    """The first greeting is refused, and the second gets a reply that can't be read."""

    replies = {1: build_command_frame(1, 10, 0x87, b"\x00\x01\x00"), 2: unreadable()}
    if readable_at is not None:
        replies[readable_at] = _pairing_required()
    client = FakeClient()
    original_write = client.write_gatt_char
    greetings = 0

    async def write(uuid, data, response=True):
        nonlocal greetings
        await original_write(uuid, data, response)
        if uuid != transport.COMMAND_UUID:
            return
        if data[13] == transport.HANDSHAKE_GREETING:
            greetings += 1
            if greetings in replies:
                client.responses.append(replies[greetings])
        elif data[13] == 0x0A:
            client.responses.append(_pairing_confirmed())

    client.write_gatt_char = write
    with patch.object(transport, "_connect", AsyncMock(return_value=client)):
        if readable_at is None:
            with pytest.raises(transport.WeberBluetoothFrameError):
                await transport.async_pair(SimpleNamespace(), ADDRESS, IDENTITY)
            # The refused greeting isn't one of the three. Nobody was asked to approve.
            assert greetings == 1 + transport.MAX_GREETINGS
            assert _requested_versions(client) == []
        else:
            result = await transport.async_pair(SimpleNamespace(), ADDRESS, IDENTITY)
            assert result.message_version == 10
            # One more greeting always follows the approval.
            assert greetings == readable_at + 1
            assert _requested_versions(client) == [10]
    assert client.disconnected


@pytest.mark.parametrize("confirmed", [True, False])
async def test_a_damaged_reply_does_not_end_the_wait_for_approval(pairing_clock, confirmed):
    replies = [_pairing_required(), _damaged_saber_greeting()]
    client = FakeClient([*replies, _pairing_confirmed()] if confirmed else replies)
    with patch.object(transport, "_connect", AsyncMock(return_value=client)):
        if confirmed:
            result = await transport.async_pair(SimpleNamespace(), ADDRESS, IDENTITY)
            assert result.appliance_id == bytes(range(16)).hex()
        else:
            with pytest.raises(transport.WeberBluetoothFrameError):
                await transport.async_pair(SimpleNamespace(), ADDRESS, IDENTITY)


async def test_pairing_continues_after_unrecognized_handshake_responses(pairing_clock):
    client = FakeClient(
        [
            build_command_frame(1, 10, 0x85, b""),
            build_command_frame(2, 10, 0x87, b"\x00\x01\xff"),
            _pairing_confirmed(),
            _pairing_confirmed(),
        ]
    )
    # A notification may repeat a valid response; polled values are deduplicated.
    original_write = client.write_gatt_char

    async def write(uuid, data, response=True):
        await original_write(uuid, data, response)
        if len(client.writes) == 5:
            client.callbacks[transport.RESPONSE_UUID](None, bytearray(_pairing_confirmed()))

    client.write_gatt_char = write
    with patch.object(transport, "_connect", AsyncMock(return_value=client)):
        result = await transport.async_pair(SimpleNamespace(), ADDRESS, IDENTITY)
    assert result.message_version == 11


async def test_stale_first_greeting_reconnects_before_approval(pairing_clock):
    stale = FakeClient()
    stale.write_gatt_char = AsyncMock(
        side_effect=[None, BleakCharacteristicNotFoundError(transport.COMMAND_UUID)]
    )
    fresh = FakeClient([_pairing_required(), _pairing_confirmed()])
    events = []
    with patch.object(transport, "_connect", AsyncMock(side_effect=[stale, fresh])):
        result = await transport.async_pair(
            SimpleNamespace(), ADDRESS, IDENTITY, progress_callback=events.append
        )
    assert result.appliance_id == bytes(range(16)).hex()
    assert events.count(SupportEvent.REQUESTED) == 1
    assert stale.disconnected and fresh.disconnected


async def test_pairing_translates_services_disappearing_after_setup(pairing_clock):
    client = FakeClient([_pairing_required()])
    client.write_gatt_char = AsyncMock(
        side_effect=[None, None, BleakCharacteristicNotFoundError(transport.COMMAND_UUID)]
    )
    with patch.object(transport, "_connect", AsyncMock(return_value=client)):
        with pytest.raises(transport.WeberBluetoothError, match="services changed"):
            await transport.async_pair(SimpleNamespace(), ADDRESS, IDENTITY)
    assert client.disconnected


class DroppingClient(FakeClient):
    """Drop the link at one command write, as a proxy or a local adapter does.

    After a drop an ESPHome proxy lists no services, so the next write reports a
    missing characteristic. BlueZ reports that it is not connected.
    """

    def __init__(self, responses, *, drop_at, proxy=True, during_write=False):
        super().__init__(responses)
        self.drop_at, self.proxy, self.during_write = drop_at, proxy, during_write
        self.commands = 0
        self.lost = Mock()

    def _drop(self):
        self.is_connected = False
        if self.proxy:
            self.characteristics.clear()
        self.lost(self)

    def _check(self, uuid):
        if self.is_connected:
            return
        if self.proxy:
            raise BleakCharacteristicNotFoundError(uuid)
        raise BleakError("Not connected")

    async def read_gatt_char(self, uuid):
        self._check(uuid)
        return await super().read_gatt_char(uuid)

    async def write_gatt_char(self, uuid, data, response=True):
        self._check(uuid)
        if uuid == transport.COMMAND_UUID:
            self.commands += 1
            if self.commands == self.drop_at and self.during_write:
                self._drop()
                raise BleakError("disconnected during write")
        await super().write_gatt_char(uuid, data, response)
        if uuid == transport.COMMAND_UUID and self.commands == self.drop_at:
            self._drop()


def _connects(*clients):
    links = iter(clients)

    async def connect(*_args, disconnected_callback, **_kwargs):
        client = next(links)
        if isinstance(client, DroppingClient):
            client.lost = disconnected_callback
        return client

    return AsyncMock(side_effect=connect)


@pytest.mark.parametrize("proxy", [True, False])
@pytest.mark.parametrize("during_write", [True, False])
async def test_link_lost_before_approval_reconnects(pairing_clock, proxy, during_write):
    """A drop around the greeting is retried, because nothing was requested yet."""
    dropped = DroppingClient([], drop_at=1, proxy=proxy, during_write=during_write)
    fresh = FakeClient([_pairing_required(), _pairing_confirmed()])
    events = []
    with patch.object(transport, "_connect", _connects(dropped, fresh)):
        result = await transport.async_pair(
            SimpleNamespace(), ADDRESS, IDENTITY, progress_callback=events.append
        )
    assert result.appliance_id == bytes(range(16)).hex()
    assert events.count(SupportEvent.REQUESTED) == 1
    # The services were fine, so the cached list is kept.
    dropped.clear_cache.assert_not_awaited()
    assert dropped.disconnected and fresh.disconnected


async def test_link_lost_on_every_attempt_is_reported_as_a_disconnect(pairing_clock):
    clients = [DroppingClient([], drop_at=1) for _ in range(3)]
    with patch.object(transport, "_connect", _connects(*clients)):
        with pytest.raises(transport.WeberBluetoothError, match="closed the Bluetooth connection"):
            await transport.async_pair(SimpleNamespace(), ADDRESS, IDENTITY)
    assert all(client.disconnected for client in clients)


@pytest.mark.parametrize("proxy", [True, False])
@pytest.mark.parametrize("during_write", [True, False])
async def test_link_lost_after_the_request_fails_without_asking_again(
    pairing_clock, proxy, during_write
):
    client = DroppingClient(
        [_pairing_required()], drop_at=2, proxy=proxy, during_write=during_write
    )
    connect = _connects(client)
    started = asyncio.get_running_loop().time()
    with patch.object(transport, "_connect", connect):
        with pytest.raises(transport.WeberBluetoothError, match="closed the Bluetooth connection"):
            await transport.async_pair(SimpleNamespace(), ADDRESS, IDENTITY)
    connect.assert_awaited_once()
    # It ends at once instead of waiting out the approval window.
    assert asyncio.get_running_loop().time() - started < 5
    assert client.disconnected


@pytest.mark.parametrize("proxy", [True, False])
@pytest.mark.parametrize("during_write", [True, False])
async def test_link_lost_after_confirmation_keeps_the_pairing(pairing_clock, proxy, during_write):
    client = DroppingClient(
        [_pairing_required(), _pairing_confirmed()],
        drop_at=3,
        proxy=proxy,
        during_write=during_write,
    )
    with patch.object(transport, "_connect", _connects(client)):
        result = await transport.async_pair(SimpleNamespace(), ADDRESS, IDENTITY)
    assert result.appliance_id == bytes(range(16)).hex()


async def test_link_lost_before_setup_can_watch_it_reconnects(pairing_clock):
    """A local link can drop while the service list settles, before it is returned."""
    dead = DroppingClient([], drop_at=0, proxy=False)
    dead.is_connected = False
    fresh = FakeClient([_pairing_required(), _pairing_confirmed()])
    with patch.object(transport, "_connect", _connects(dead, fresh)):
        result = await transport.async_pair(SimpleNamespace(), ADDRESS, IDENTITY)
    assert result.appliance_id == bytes(range(16)).hex()
    assert dead.disconnected


async def test_link_lost_with_the_greeting_reply_queued_reconnects(pairing_clock):
    dropped = DroppingClient([], drop_at=1)
    drop = dropped._drop

    def reply_then_drop():
        dropped.callbacks[transport.RESPONSE_UUID](None, bytearray(_pairing_required()))
        drop()

    dropped._drop = reply_then_drop
    fresh = FakeClient([_pairing_required(), _pairing_confirmed()])
    events = []
    with patch.object(transport, "_connect", _connects(dropped, fresh)):
        await transport.async_pair(
            SimpleNamespace(), ADDRESS, IDENTITY, progress_callback=events.append
        )
    assert dropped.commands == 1
    assert events.count(SupportEvent.REQUESTED) == 1


@pytest.mark.parametrize("greeting", [True, False])
async def test_link_lost_after_an_unusable_reply_keeps_its_frame_evidence(pairing_clock, greeting):
    frame = _opaque_saber_greeting()
    clients = [
        DroppingClient([] if greeting else [_pairing_required()], drop_at=1 if greeting else 2)
        for _ in range(3 if greeting else 1)
    ]

    def replying(client, drop):
        def reply_then_drop():
            client.callbacks[transport.RESPONSE_UUID](None, bytearray(frame))
            drop()

        return reply_then_drop

    for client in clients:
        client._drop = replying(client, client._drop)
    with patch.object(transport, "_connect", _connects(*clients)):
        with pytest.raises(
            transport.WeberBluetoothError, match="closed the Bluetooth connection"
        ) as caught:
            await transport.async_pair(SimpleNamespace(), ADDRESS, IDENTITY)
    assert caught.value.frame_summary.received_bytes == len(frame)


@pytest.mark.parametrize("command", [1, 2, 3])
async def test_write_error_on_a_live_link_is_not_called_a_disconnect(pairing_clock, command):
    client = FakeClient([_pairing_required(), _pairing_confirmed()])
    write, count = client.write_gatt_char, 0

    async def failing(uuid, data, response=True):
        nonlocal count
        count += uuid == transport.COMMAND_UUID
        if count == command and uuid == transport.COMMAND_UUID:
            raise BleakError("write refused")
        await write(uuid, data, response)

    client.write_gatt_char = failing
    with patch.object(transport, "_connect", AsyncMock(return_value=client)):
        with pytest.raises(BleakError, match="write refused"):
            await transport.async_pair(SimpleNamespace(), ADDRESS, IDENTITY)
    assert client.disconnected


async def test_pairing_rejects_invalid_decoded_identity(pairing_clock):
    client = FakeClient([_pairing_required(), _pairing_confirmed()])
    with (
        patch.object(transport, "_connect", AsyncMock(return_value=client)),
        patch.object(
            transport,
            "_pairing_payload",
            side_effect=[
                (0xF1, None),
                (0x85, {"kind": "pairing_response", "status": "CONFIRMED", "appliance_id": "bad"}),
            ],
        ),
    ):
        with pytest.raises(transport.WeberBluetoothError, match="invalid appliance identity"):
            await transport.async_pair(SimpleNamespace(), ADDRESS, IDENTITY)
    assert client.disconnected


async def test_pairing_keeps_version_when_decoder_has_no_integer_version(pairing_clock):
    client = FakeClient([_pairing_required(), _pairing_confirmed()])
    with (
        patch.object(transport, "_connect", AsyncMock(return_value=client)),
        patch.object(
            transport,
            "_pairing_payload",
            side_effect=[
                (0x87, {"kind": "error", "error_type": "UNSUPPORTED_MESSAGE_VERSION"}),
                (0xF1, None),
                (
                    0x85,
                    {"kind": "pairing_response", "status": "CONFIRMED", "appliance_id": "11" * 16},
                ),
            ],
        ),
        patch.object(
            transport,
            "_decoded",
            return_value={"envelope": {"body_plain_candidate": {"message_version": None}}},
        ),
    ):
        # Each stage needs a fresh transport frame to pass polling deduplication.
        client.responses = [b"error", b"required", b"confirmed"]
        result = await transport.async_pair(SimpleNamespace(), ADDRESS, IDENTITY)
    assert result.message_version == 11


HUB_PATH = "/org/bluez/hci0/dev_AA_BB_CC_DD_EE_FF"
SERVICE_PATH = f"{HUB_PATH}/service0017"


class LocalHub(FakeClient):
    """A link whose list is built by Bleak's own BlueZ code from D-Bus signals.

    ``late`` maps a clock time to the signals BlueZ sends then. The list keeps
    its first contents until something reads it again, as Bleak's does.
    """

    def __init__(self, clock, late, responses=None) -> None:
        super().__init__(responses)
        self.clock, self.late = clock, dict(late)
        self.manager = BlueZManager()
        self.backend_id = BleakBackend.BLUEZ_DBUS
        self.drops_at: float | None = None
        self.manager._properties[HUB_PATH] = {
            "org.bluez.Device1": {
                "Adapter": "/org/bluez/hci0",
                "Connected": True,
                "ServicesResolved": False,
            }
        }
        self._backend = SimpleNamespace(
            services=None,
            is_connected=True,
            _device_path=HUB_PATH,
            _requested_services=None,
        )
        self._backend._get_services = self._read_services
        self.reads = 0
        del self.services

    async def _read_services(self):
        self.deliver()
        self.reads += 1
        with patch(
            "bleak.backends.bluezdbus.client.get_global_bluez_manager",
            AsyncMock(return_value=self.manager),
        ):
            return await BleakClientBlueZDBus._get_services(self._backend)

    def deliver(self) -> None:
        for when in sorted(self.late):
            if when <= self.clock.now:
                for message in self.late.pop(when):
                    self.manager._parse_msg(message)
        if self.drops_at is not None and self.drops_at <= self.clock.now:
            self.is_connected = self._backend.is_connected = False

    def __getattr__(self, name):
        if name == "services":
            if self._backend.services is None:
                raise BleakError("Service Discovery has not been performed yet")
            return self._backend.services
        raise AttributeError(name)


def _signal(path, interface, member, signature, body) -> Message:
    return Message(
        message_type=MessageType.SIGNAL,
        path=path,
        interface=interface,
        member=member,
        signature=signature,
        body=body,
    )


def _added(path, interface, **properties) -> Message:
    return _signal(
        "/",
        "org.freedesktop.DBus.ObjectManager",
        "InterfacesAdded",
        "oa{sa{sv}}",
        [path, {interface: properties}],
    )


def _resolved() -> Message:
    return _signal(
        HUB_PATH,
        "org.freedesktop.DBus.Properties",
        "PropertiesChanged",
        "sa{sv}as",
        ["org.bluez.Device1", {"ServicesResolved": Variant("b", True)}, []],
    )


def _published(*uuids) -> list[Message]:
    """The signals for the appliance service and the given characteristics."""
    flags = {
        transport.COMMAND_UUID: ["write"],
        transport.RESPONSE_UUID: ["read", "notify"],
        transport.STATUS_UUID: ["read", "notify"],
        transport.NOTIFICATION_UUID: ["notify"],
        transport.SESSION_UUID: ["write"],
    }
    return [
        _added(
            SERVICE_PATH,
            "org.bluez.GattService1",
            UUID=Variant("s", transport.APPLIANCE_SERVICE_UUID),
            Device=Variant("o", HUB_PATH),
            Primary=Variant("b", True),
        ),
        *(
            _added(
                f"{SERVICE_PATH}/char{24 + list(flags).index(uuid):04x}",
                "org.bluez.GattCharacteristic1",
                UUID=Variant("s", uuid),
                Service=Variant("o", SERVICE_PATH),
                Flags=Variant("as", flags[uuid]),
                MTU=Variant("q", 517),
            )
            for uuid in uuids
        ),
    ]


ALL_CHANNELS = (
    transport.COMMAND_UUID,
    transport.RESPONSE_UUID,
    transport.STATUS_UUID,
    transport.NOTIFICATION_UUID,
    transport.SESSION_UUID,
)


async def _pair_locally(hubs, **kwargs):
    """Pair through the real connection path with Bleak's first list per link."""

    async def establish(*_args, **_kwargs):
        hub = hubs[establish.calls]
        establish.calls += 1
        await hub._backend._get_services()
        return hub

    establish.calls = 0
    journal = SupportJournal()
    with (
        patch.object(
            transport.bluetooth,
            "async_ble_device_from_address",
            return_value=SimpleNamespace(address=ADDRESS),
        ),
        patch.object(transport, "establish_connection", establish),
    ):
        try:
            return (
                await transport.async_pair(
                    SimpleNamespace(),
                    ADDRESS,
                    IDENTITY,
                    service_list_callback=journal.record_service_list,
                    **kwargs,
                ),
                journal.snapshot(),
                establish.calls,
            )
        except transport.WeberBluetoothError as err:
            return err, journal.snapshot(), establish.calls


@pytest.mark.parametrize(
    ("early", "first_services"),
    [((), 0), ((transport.COMMAND_UUID, transport.RESPONSE_UUID), 1)],
    ids=["empty_list", "channels_without_session"],
)
async def test_pairing_waits_for_services_published_after_resolved(
    pairing_clock, early, first_services
):
    """BlueZ can say "resolved" first; the services follow on the same link."""
    start = [*(_published(*early) if early else []), _resolved()]
    hub = LocalHub(
        pairing_clock,
        {0.0: start, 0.1: _published(*ALL_CHANNELS)},
        [_pairing_required(), _pairing_confirmed()],
    )
    result, events, links = await _pair_locally([hub])
    assert result.appliance_id == bytes(range(16)).hex()
    assert links == 1
    hub.clear_cache.assert_not_awaited()
    assert any(uuid == transport.SESSION_UUID for uuid, _, _ in hub.writes)
    assert events[0]["event"] == "bluetooth_service_list"
    assert events[0]["service_list"] == {
        "local_adapter": True,
        "first_services": first_services,
        "first_complete": bool(early),
        "services": 1,
        "complete": True,
        "settled": True,
        "link_lost": False,
        "seconds": 0.5,
        "missing": [],
    }


async def test_pairing_reports_a_service_list_that_never_fills(pairing_clock):
    """A failed discovery also reads as resolved, and waiting cannot fix it."""
    hubs = [LocalHub(pairing_clock, {0.0: [_resolved()]}) for _ in range(3)]
    error, events, links = await _pair_locally(hubs)
    assert "services were not ready" in str(error)
    assert links == 3
    assert all(hub.disconnected and not hub.writes for hub in hubs)
    lists = [event["service_list"] for event in events]
    assert len(lists) == 3
    assert all(
        item["missing"] == ["service", "command", "response"]
        and item["services"] == 0
        and item["seconds"] == transport.SERVICE_LIST_TIMEOUT
        and not item["settled"]
        for item in lists
    )


@pytest.mark.parametrize("drops_at", [0.0, 0.2])
async def test_pairing_reconnects_when_the_link_drops_before_the_list_fills(
    pairing_clock, drops_at
):
    dropped = LocalHub(pairing_clock, {0.0: [_resolved()]})
    dropped.drops_at = drops_at
    hub = LocalHub(
        pairing_clock,
        {0.0: [*_published(*ALL_CHANNELS), _resolved()]},
        [_pairing_required(), _pairing_confirmed()],
    )
    advance = transport.asyncio.sleep.side_effect

    async def advance_and_deliver(delay):
        await advance(delay)
        dropped.deliver()

    transport.asyncio.sleep.side_effect = advance_and_deliver
    if drops_at == 0.0:
        read = dropped._backend._get_services

        async def read_then_drop():
            await read()
            dropped.is_connected = dropped._backend.is_connected = False

        dropped.drops_at = None
        dropped._backend._get_services = read_then_drop
    result, events, links = await _pair_locally([dropped, hub])
    assert result.appliance_id == bytes(range(16)).hex()
    assert links == 2
    assert dropped.disconnected and not dropped.writes
    assert [event["service_list"]["link_lost"] for event in events] == [True, False]


@pytest.mark.parametrize(
    "failure",
    [BleakError("gone"), KeyError("org.bluez.GattService1"), AttributeError("renamed in Bleak")],
)
async def test_failed_second_reading_keeps_the_first_list(pairing_clock, failure):
    hub = LocalHub(
        pairing_clock,
        {0.0: [*_published(*ALL_CHANNELS), _resolved()]},
        [_pairing_required(), _pairing_confirmed()],
    )
    read = hub._backend._get_services

    async def read_once():
        if hub.reads:
            raise failure
        return await read()

    hub._backend._get_services = read_once
    result, events, _links = await _pair_locally([hub])
    assert result.appliance_id == bytes(range(16)).hex()
    assert events[0]["service_list"]["settled"] is False
    assert events[0]["service_list"]["complete"] is True


async def test_cancelling_while_the_list_fills_releases_the_link(pairing_clock):
    hub = LocalHub(pairing_clock, {0.0: [_resolved()]})
    transport.asyncio.sleep.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await _pair_locally([hub])
    assert hub.disconnected


async def test_proxy_service_list_is_recorded_without_waiting(pairing_clock):
    client = FakeClient([_pairing_required(), _pairing_confirmed()])
    _set_appliance_table(client)
    recorded = []
    assert not await transport._async_settle_service_list(client, recorded.append)
    assert pairing_clock.now == 0.0
    assert (recorded[0].local_adapter, recorded[0].complete, recorded[0].settled) == (
        False,
        True,
        False,
    )


async def test_dropped_proxy_link_is_recorded_but_not_retried_here(pairing_clock):
    client = FakeClient()
    client.is_connected = False
    recorded = []
    assert not await transport._async_settle_service_list(client, recorded.append)
    assert recorded[0].link_lost is True


def test_home_assistant_reports_the_local_adapter_as_bluez() -> None:
    """The wait depends on this name; Home Assistant's wrapper passes it through."""
    with patch("platform.system", return_value="Linux"):
        backend, name = get_platform_client_backend_type()
    assert backend is BleakClientBlueZDBus
    wrapper = HaBleakClientWrapper.__new__(HaBleakClientWrapper)
    wrapper._backend_id = name
    assert wrapper.backend_id == BleakBackend.BLUEZ_DBUS


def test_portable_table_is_complete_without_appliance_channels() -> None:
    assert (
        transport._missing_channels(
            {
                transport.PORTABLE_SERVICE_UUID: set(),
                transport.PORTABLE_TEMPERATURE_UUID: {"notify"},
            }
        )
        == ()
    )


async def test_qualification_waits_for_a_late_service_list(pairing_clock):
    """Discovery must not judge a controller from half of its table."""
    hub = LocalHub(
        pairing_clock,
        {
            0.0: [*_published(transport.COMMAND_UUID, transport.RESPONSE_UUID), _resolved()],
            0.1: _published(*ALL_CHANNELS),
        },
    )
    await hub._backend._get_services()
    evidence = transport.TransportEvidence(
        transport.TransportFamily.UNKNOWN,
        transport.Qualification.NEEDS_GATT,
        verify_gatt_family=True,
    )
    with (
        patch.object(
            transport.bluetooth,
            "async_ble_device_from_address",
            return_value=SimpleNamespace(address=ADDRESS),
        ),
        patch.object(transport, "establish_connection", AsyncMock(return_value=hub)) as establish,
    ):
        result = await transport.async_qualify_gatt(SimpleNamespace(), ADDRESS, evidence)
    assert result.family is transport.TransportFamily.SABER
    establish.assert_awaited_once()
    assert not hub.writes and hub.disconnected


async def test_live_read_gets_a_dropped_link_back_without_reconnecting(pairing_clock):
    """One connection attempt means one; the caller reports the lost link."""
    hub = LocalHub(pairing_clock, {0.0: [_resolved()]})
    await hub._backend._get_services()
    hub.is_connected = False
    with (
        patch.object(
            transport.bluetooth,
            "async_ble_device_from_address",
            return_value=SimpleNamespace(address=ADDRESS),
        ),
        patch.object(transport, "establish_connection", AsyncMock(return_value=hub)) as establish,
    ):
        assert await transport._connect(SimpleNamespace(), ADDRESS) is hub
    establish.assert_awaited_once()


@pytest.mark.parametrize(
    "named,expected", [(0, 10), (4, 10), (5, 5), (9, 9), (11, 10), (12, 10), (255, 10)]
)
async def test_greeting_only_negotiates_supported_lower_versions(pairing_clock, named, expected):
    refusal = build_command_frame(1, named, 0x87, b"\x00\x01\x00")
    client = FakeClient([refusal, _pairing_required()])
    original = client.write_gatt_char

    async def write(uuid, data, response=True):
        await original(uuid, data, response)
        if uuid == transport.COMMAND_UUID:
            if data[13] == 0x0A:
                client.responses.extend([refusal, _pairing_confirmed()])
            elif len(client.writes) == 2:
                client.callbacks[transport.RESPONSE_UUID](None, bytearray(refusal))

    client.write_gatt_char = write
    with patch.object(transport, "_connect", AsyncMock(return_value=client)):
        result = await transport.async_pair(SimpleNamespace(), ADDRESS, IDENTITY)
    assert result.message_version == expected
    assert _requested_versions(client) == [expected]
    assert [data[12] for uuid, data, _ in client.writes if uuid == transport.COMMAND_UUID] == [
        11,
        expected,
        expected,
        expected,
    ]


async def test_greeting_and_approval_never_climb_back_or_replay_on_silence(pairing_clock):
    refusals = [
        build_command_frame(index, version, 0x87, b"\x00\x01\x00")
        for index, version in enumerate([9, 11, 8, 255], 1)
    ]
    client = FakeClient([*refusals[:2], _pairing_required(), *refusals[2:], *refusals])
    with (
        patch.object(transport, "_connect", AsyncMock(return_value=client)),
        pytest.raises(transport.WeberBluetoothError, match="did not confirm"),
    ):
        await transport.async_pair(SimpleNamespace(), ADDRESS, IDENTITY, initial_version=255)
    assert _requested_versions(client) == [8, 7, 6]
    assert [data[12] for uuid, data, _ in client.writes if uuid == transport.COMMAND_UUID] == [
        11,
        9,
        8,
        8,
        7,
        6,
    ]


@pytest.mark.parametrize("extra", [[], [build_command_frame(2, 5, 0x87, b"\x00\x01\xff")]])
async def test_lower_greeting_and_silent_request_are_each_written_once(pairing_clock, extra):
    client = FakeClient([build_command_frame(1, 5, 0x87, b"\x00\x01\x00"), *extra])
    with (
        patch.object(transport, "_connect", AsyncMock(return_value=client)),
        pytest.raises(transport.WeberBluetoothError, match="did not confirm"),
    ):
        await transport.async_pair(SimpleNamespace(), ADDRESS, IDENTITY)
    assert [data[12] for uuid, data, _ in client.writes if uuid == transport.COMMAND_UUID] == [
        11,
        5,
        5,
    ]


@pytest.mark.parametrize("named", [0, 255])
@pytest.mark.parametrize("newest", [8, 5])
async def test_greeting_reaches_an_older_hub_that_names_no_usable_version(
    pairing_clock, newest, named
):
    refusals = [
        build_command_frame(step, named, 0x87, b"\x00\x01\x00") for step in range(11 - newest)
    ]
    client = FakeClient([*refusals, _pairing_required(), _pairing_confirmed()])
    with patch.object(transport, "_connect", AsyncMock(return_value=client)):
        result = await transport.async_pair(SimpleNamespace(), ADDRESS, IDENTITY)
    assert result.message_version == newest
    assert _requested_versions(client) == [newest]


async def test_refusing_every_version_never_requests_approval(pairing_clock):
    client = FakeClient(
        [build_command_frame(step, 255, 0x87, b"\x00\x01\x00") for step in range(8)]
    )
    with (
        patch.object(transport, "_connect", AsyncMock(return_value=client)),
        pytest.raises(transport.WeberBluetoothError, match="every message version"),
    ):
        await transport.async_pair(SimpleNamespace(), ADDRESS, IDENTITY)
    assert [data[12] for uuid, data, _ in client.writes if uuid == transport.COMMAND_UUID] == list(
        range(11, 4, -1)
    )
