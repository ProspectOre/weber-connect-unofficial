"""Protocol-level tests for Home Assistant Bluetooth and proxy connections."""

from __future__ import annotations

import asyncio
import weakref
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, Mock, call, patch

import pytest
from bleak.backends.device import BLEDevice
from bleak.exc import BleakCharacteristicNotFoundError, BleakError
from bleak_retry_connector import BleakOutOfConnectionSlotsError
from habluetooth.wrappers import HaBleakClientWrapper

from custom_components.weber_connect import bluetooth as transport
from custom_components.weber_connect.models import CompanionIdentity
from custom_components.weber_connect.saber_frames import build_command_frame, crc8
from custom_components.weber_connect.support import SupportEvent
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
        connection_callback=None,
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
            transport.bluetooth,
            "async_address_reachability_diagnostics",
            return_value="unknown (never seen by any scanner)",
        ),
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
async def test_connect_explains_why_no_proxy_can_reach_the_hub() -> None:
    with (
        patch.object(
            transport.bluetooth,
            "async_ble_device_from_address",
            return_value=None,
        ),
        patch.object(
            transport.bluetooth,
            "async_address_reachability_diagnostics",
            return_value="The active proxy last saw it five minutes ago.",
        ) as diagnostics,
        patch.object(
            transport.bluetooth,
            "async_process_advertisements",
            AsyncMock(side_effect=TimeoutError),
        ) as wait,
    ):
        with pytest.raises(transport.WeberBluetoothError, match="five minutes ago"):
            await transport._connect(SimpleNamespace(), ADDRESS)

    diagnostics.assert_called_once_with(
        ANY,
        ADDRESS,
        transport.bluetooth.BluetoothReachabilityIntent.CONNECTION,
    )
    assert wait.await_args.args[-1] == transport.ADVERTISEMENT_WAIT_SECONDS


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
