"""Simulated real-crypto SiLabs lifecycle; no hardware or cloud is contacted."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from bleak.exc import BleakCharacteristicNotFoundError, BleakError

from custom_components.weber_connect import bluetooth as ble
from custom_components.weber_connect import silabs_pairing as pairing
from custom_components.weber_connect.models import CompanionIdentity
from custom_components.weber_connect.silabs_frames import build_outgoing_frame, parse_incoming_frame
from custom_components.weber_connect.silabs_secure import (
    ExchangeState,
    SiLabsCipher,
    SiLabsExchange,
    SiLabsSecurityError,
    SiLabsSigningKeys,
)

COMPANION_ID = bytes(range(16))
APPLIANCE_ID = bytes(range(16, 32))


class Peer:
    """An offline peer checks actual frame and GCM bytes in both directions."""

    def __init__(self, status: int = 0, *, first_response_counter: int | None = None) -> None:
        self.next_counter = first_response_counter
        self.keys = SiLabsSigningKeys.generate()
        self.replies: asyncio.Queue[bytes] = asyncio.Queue()
        self.writes: list[bytes] = []
        self.cipher: SiLabsCipher | None = None
        self.status = status
        self.capabilities = b"\x01\x01\x04\x18\x01\x02"
        self.silent = False
        self.version = 11

    async def async_write(self, raw: bytes) -> None:
        self.writes.append(raw)
        if self.silent:
            return
        frame = parse_incoming_frame(raw)
        counter = frame.sequence
        if self.next_counter is not None:
            counter = (2 << 28) | self.next_counter
            self.next_counter += 1
        if frame.encrypted:
            assert self.cipher is not None
            assert self.cipher.open(frame.body) == bytes((self.version, 0x0E))
            body = bytes((self.version, 0x88)) + self.capabilities
            await self.replies.put(
                build_outgoing_frame(counter, self.cipher.seal(body), encrypted=True)
            )
        elif frame.body[1] == 0x0A:
            assert frame.body[2:18] == COMPANION_ID
            self.cipher = SiLabsCipher(self.keys, frame.body[18:82])
            body = (
                bytes((self.version, 0x85))
                + APPLIANCE_ID
                + self.keys.public_key
                + bytes((self.status,))
            )
            await self.replies.put(build_outgoing_frame(counter, body))
        else:
            assert frame.body == bytes((self.version, 0x70)) + COMPANION_ID
            assert self.cipher is not None
            await self.replies.put(
                build_outgoing_frame(
                    counter, self.cipher.seal(bytes((self.version, 0xF2))), encrypted=True
                )
            )

    async def async_receive(self) -> bytes:
        return await self.replies.get()


async def test_ep_thermometer_uses_its_own_notification_counter() -> None:
    # The RC12 USB report shows request 1 answered by counter 28 on boot 2.
    peer = Peer(first_response_counter=28)
    exchange = SiLabsExchange(COMPANION_ID, "HA", SiLabsSigningKeys.generate())
    async with asyncio.timeout(1):
        result = await pairing.async_pair_exchange(peer, exchange)
        capabilities = await pairing.async_resume_exchange(peer, result.credentials)
    assert result.capabilities == capabilities == {"probe_count": 4, "max_wireless_probes": 2}
    assert [parse_incoming_frame(raw).sequence for raw in peer.writes] == [1, 2, 3, 1, 2]


async def test_pair_store_reload_and_authenticated_resume_without_pairing_request() -> None:
    keys = SiLabsSigningKeys.generate()
    peer = Peer()
    exchange = SiLabsExchange(COMPANION_ID, "HA", keys)
    progress = Mock()
    result = await pairing.async_pair_exchange(peer, exchange, progress_callback=progress)
    assert result.appliance_id == APPLIANCE_ID.hex()
    assert result.capabilities == {"probe_count": 4, "max_wireless_probes": 2}
    assert exchange.state is ExchangeState.ACTIVE
    assert [args.args[0].value for args in progress.call_args_list] == [
        "pairing_request_sent",
        "pairing_confirmed",
        "handshake_sent",
        "capabilities_requested",
    ]
    saved = result.credentials
    restored_keys = SiLabsSigningKeys.from_private_scalar(saved.keys.private_scalar)
    restored = type(saved)(
        saved.companion_id,
        saved.appliance_id,
        restored_keys,
        saved.peer_public_key,
        saved.message_version,
    )
    peer.writes.clear()
    capabilities = await pairing.async_resume_exchange(peer, restored)
    assert capabilities == result.capabilities
    assert len(peer.writes) == 2
    assert parse_incoming_frame(peer.writes[0]).body[1] == 0x70
    with pytest.raises(SiLabsSecurityError):
        SiLabsExchange(COMPANION_ID, "HA", keys).capabilities_request(1)
    with pytest.raises(SiLabsSecurityError):
        exchange.restore(APPLIANCE_ID, peer.keys.public_key, 11)
    for appliance, version in ((b"short", 11), (APPLIANCE_ID, 4)):
        with pytest.raises(SiLabsSecurityError):
            SiLabsExchange(COMPANION_ID, "HA", keys).restore(
                appliance, peer.keys.public_key, version
            )


@pytest.mark.parametrize("status", [1, 2, 3])
async def test_rejected_timeout_and_unknown_status_never_start_secure_setup(status: int) -> None:
    peer = Peer(status)
    with pytest.raises(SiLabsSecurityError):
        await pairing.async_pair_exchange(
            peer, SiLabsExchange(COMPANION_ID, "HA", SiLabsSigningKeys.generate())
        )
    assert len(peer.writes) == 1


async def test_pairing_timeout_and_cancellation_clear_unconfirmed_session() -> None:
    peer = Peer()
    peer.silent = True
    exchange = SiLabsExchange(COMPANION_ID, "HA", SiLabsSigningKeys.generate())
    with pytest.raises(TimeoutError):
        await pairing.async_pair_exchange(peer, exchange, confirmation_timeout=0.01)
    assert exchange.state is ExchangeState.CANCELLED and exchange.cipher is None
    exchange = SiLabsExchange(COMPANION_ID, "HA", SiLabsSigningKeys.generate())
    task = asyncio.create_task(pairing.async_pair_exchange(peer, exchange))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert exchange.state is ExchangeState.CANCELLED


def _refuse(peer: Peer, *replies: bytes, then_version: int | None = None):
    """Answer the next pairing requests with these bodies, then normally."""

    original, pending = peer.async_write, list(replies)

    async def write(raw: bytes) -> None:
        if not pending:
            await original(raw)
            return
        peer.writes.append(raw)
        if then_version is not None:
            peer.version = then_version
        await peer.replies.put(
            build_outgoing_frame(parse_incoming_frame(raw).sequence, pending.pop(0))
        )

    return patch.object(peer, "async_write", side_effect=write)


@pytest.mark.parametrize("version", [10, 9, 5])
async def test_pairing_adopts_the_version_the_controller_reports(version: int) -> None:
    peer = Peer()
    refusal = bytes((version, 0x87)) + b"\x00\x01\x00"
    with _refuse(peer, refusal, then_version=version):
        result = await pairing.async_pair_exchange(
            peer, SiLabsExchange(COMPANION_ID, "HA", SiLabsSigningKeys.generate())
        )
    assert result.message_version == result.credentials.message_version == version
    assert [parse_incoming_frame(raw).body[0] for raw in peer.writes[:2]] == [11, version]


@pytest.mark.parametrize("version", [4, 11, 12])
async def test_pairing_steps_down_when_the_reported_version_cannot_be_used(version: int) -> None:
    peer = Peer()
    with _refuse(peer, bytes((version, 0x87)) + b"\x00\x01\x00", then_version=10):
        result = await pairing.async_pair_exchange(
            peer, SiLabsExchange(COMPANION_ID, "HA", SiLabsSigningKeys.generate())
        )
    assert result.message_version == 10


async def test_pairing_stops_when_every_version_is_refused() -> None:
    peer = Peer()
    with _refuse(peer, *[b"\x0b\x87\x00\x01\x00"] * 7):
        with pytest.raises(SiLabsSecurityError, match="version"):
            await pairing.async_pair_exchange(
                peer, SiLabsExchange(COMPANION_ID, "HA", SiLabsSigningKeys.generate())
            )
    versions = [parse_incoming_frame(raw).body[0] for raw in peer.writes]
    assert versions == [11, 10, 9, 8, 7, 6, 5]


@pytest.mark.parametrize("payload", [b"\x00\x01\x01", b"\x00\x02\x00", b""])
async def test_other_errors_do_not_end_the_wait_for_approval(payload: bytes) -> None:
    peer = Peer()
    original = peer.async_write

    async def write(raw: bytes) -> None:
        if not peer.writes:
            await peer.replies.put(build_outgoing_frame(1, b"\x0b\x87" + payload))
        await original(raw)

    with patch.object(peer, "async_write", side_effect=write):
        result = await pairing.async_pair_exchange(
            peer, SiLabsExchange(COMPANION_ID, "HA", SiLabsSigningKeys.generate())
        )
    assert result.message_version == 11


async def test_pairing_accepts_an_approval_with_more_than_it_needs() -> None:
    peer = Peer()
    original = peer.replies.put

    async def put(raw: bytes) -> None:
        frame = parse_incoming_frame(raw)
        if not frame.encrypted:
            raw = build_outgoing_frame(frame.sequence, frame.body + b"later field") + b"padding"
        await original(raw)

    with patch.object(peer.replies, "put", side_effect=put):
        result = await pairing.async_pair_exchange(
            peer, SiLabsExchange(COMPANION_ID, "HA", SiLabsSigningKeys.generate())
        )
    assert result.appliance_id == APPLIANCE_ID.hex()


def test_adopting_a_version_requires_an_awaiting_request() -> None:
    exchange = SiLabsExchange(COMPANION_ID, "HA", SiLabsSigningKeys.generate())
    with pytest.raises(SiLabsSecurityError):
        exchange.retry_version(10, 2)


async def test_receive_budget_is_bounded_and_unrelated_messages_cannot_advance_pairing() -> None:
    peer = Peer()
    await peer.replies.put(build_outgoing_frame(1, b"\x0b\x81"))
    await peer.replies.put(build_outgoing_frame(1, b"x", encrypted=True))
    await peer.replies.put(build_outgoing_frame(1, b""))
    result = await pairing.async_pair_exchange(
        peer, SiLabsExchange(COMPANION_ID, "HA", SiLabsSigningKeys.generate())
    )
    assert result.capabilities["probe_count"] == 4
    with patch.object(pairing, "MAX_RESPONSES", 1):
        await peer.replies.put(b"unused")
        with pytest.raises(SiLabsSecurityError, match="Too many"):
            await pairing._receive(peer, lambda _raw: False, 1)


@pytest.mark.parametrize("invalid", [b"\x0b", b"\x0c\x88", b"\x0b\x88\x01\x02\x00"])
async def test_invalid_authenticated_capabilities_are_rejected(invalid: bytes) -> None:
    keys = SiLabsSigningKeys.generate()
    peer = Peer()
    peer.cipher = SiLabsCipher(peer.keys, keys.public_key)
    exchange = SiLabsExchange(COMPANION_ID, "HA", keys)
    exchange.restore(APPLIANCE_ID, peer.keys.public_key, 11)
    writes = 0

    async def write(raw: bytes) -> None:
        nonlocal writes
        writes += 1
        body = b"\x0b\xf2" if writes == 1 else invalid
        frame = parse_incoming_frame(raw)
        await peer.replies.put(
            build_outgoing_frame(frame.sequence, peer.cipher.seal(body), encrypted=True)
        )

    with patch.object(peer, "async_write", side_effect=write):
        with pytest.raises(ValueError):
            await pairing.async_negotiate(peer, exchange, 1)


async def test_capability_negotiation_ignores_unrelated_plain_and_authenticated_frames() -> None:
    peer = Peer()
    original = peer.async_write

    async def write(raw: bytes) -> None:
        frame = parse_incoming_frame(raw)
        if frame.encrypted:
            assert peer.cipher is not None
            await peer.replies.put(build_outgoing_frame(20, b"\x0b\x88"))
            await peer.replies.put(
                build_outgoing_frame(20, peer.cipher.seal(b"\x0b\x81"), encrypted=True)
            )
        elif len(frame.body) >= 2 and frame.body[1] == 0x70:
            assert peer.cipher is not None
            await peer.replies.put(build_outgoing_frame(20, b"\x0b\xf1"))
            await peer.replies.put(
                build_outgoing_frame(19, peer.cipher.seal(b"\x0b\x81"), encrypted=True)
            )
        await original(raw)

    with patch.object(peer, "async_write", side_effect=write):
        result = await pairing.async_pair_exchange(
            peer, SiLabsExchange(COMPANION_ID, "HA", SiLabsSigningKeys.generate())
        )
    assert result.capabilities["probe_count"] == 4


@pytest.mark.parametrize("unanswered", [1, 2, 3])
@pytest.mark.parametrize("reply", ["silence", "greet again", "another session"])
async def test_greeting_is_repeated_until_the_controller_answers(
    unanswered: int, reply: str
) -> None:
    peer = Peer()
    original = peer.async_write
    missed = 0

    async def write(raw: bytes) -> None:
        nonlocal missed
        frame = parse_incoming_frame(raw)
        if not frame.encrypted and frame.body[1] == 0x70 and missed < unanswered:
            missed += 1
            peer.writes.append(raw)
            if reply == "greet again":
                await peer.replies.put(build_outgoing_frame(30 + missed, b"\x0b\xf0"))
            elif reply == "another session":
                await peer.replies.put(build_outgoing_frame(30 + missed, bytes(40), encrypted=True))
            return
        await original(raw)

    exchange = SiLabsExchange(COMPANION_ID, "HA", SiLabsSigningKeys.generate())
    progress = Mock()
    with (
        patch.object(peer, "async_write", side_effect=write),
        patch.object(pairing, "GREETING_INTERVAL", 0.05),
    ):
        if unanswered == 3:
            failure = SiLabsSecurityError if reply == "another session" else TimeoutError
            with pytest.raises(failure):
                await pairing.async_pair_exchange(peer, exchange, progress_callback=progress)
        else:
            result = await pairing.async_pair_exchange(peer, exchange, progress_callback=progress)
            assert result.capabilities["probe_count"] == 4
    sequences = [parse_incoming_frame(raw).sequence for raw in peer.writes]
    assert sequences == list(range(1, len(sequences) + 1))
    # At most three greetings follow the pairing request.
    assert len(sequences) == (4 if unanswered == 3 else unanswered + 3)
    steps = [args.args[0].value for args in progress.call_args_list]
    assert steps.count("handshake_sent") == 1


async def test_forgotten_pairing_ends_the_greetings_with_an_explanation() -> None:
    peer = Peer()
    result = await pairing.async_pair_exchange(
        peer, SiLabsExchange(COMPANION_ID, "HA", SiLabsSigningKeys.generate())
    )
    peer.writes.clear()
    peer.silent = True
    await peer.replies.put(build_outgoing_frame(5, b"\x0b\xf1"))
    with (
        patch.object(pairing, "GREETING_INTERVAL", 0.05),
        pytest.raises(SiLabsSecurityError, match="Pair it again"),
    ):
        await pairing.async_resume_exchange(peer, result.credentials)
    assert len(peer.writes) == 1


class GattClient:
    def __init__(self, peer: Peer, properties: set[str] | None = None) -> None:
        self.peer = peer
        self.response = SimpleNamespace(properties=properties or {"read"})
        self.command = SimpleNamespace(properties={"write"})
        self.services = SimpleNamespace(get_characteristic=self.characteristic)
        self.is_connected = True
        self.disconnect = AsyncMock()
        self.callback = None
        self.start_notify = AsyncMock(side_effect=self.subscribe)

    def characteristic(self, uuid: str) -> object:
        return {ble.COMMAND_UUID: self.command, ble.RESPONSE_UUID: self.response}.get(uuid)

    async def subscribe(self, _uuid: str, callback: object) -> None:
        self.callback = callback

    async def write_gatt_char(self, _uuid: str, raw: bytes, *, response: bool) -> None:
        assert response
        await self.peer.async_write(raw)
        if self.callback is not None:
            while not self.peer.replies.empty():
                self.callback(None, bytearray(self.peer.replies.get_nowait()))

    async def read_gatt_char(self, _uuid: str) -> bytes:
        return self.peer.replies.get_nowait() if not self.peer.replies.empty() else b""


@pytest.mark.parametrize(
    ("ack", "status_route"),
    [
        (b"\xf2", True),
        (build_outgoing_frame(29, b"\x0b\xf2"), False),
    ],
)
async def test_ep_ack_only_prompts_an_authenticated_capability_read(
    ack: bytes, status_route: bool
) -> None:
    peer = Peer(first_response_counter=28)
    client = GattClient(peer, {"notify"})
    status = SimpleNamespace(properties={"notify"})
    previous = client.services.get_characteristic
    client.services.get_characteristic = lambda uuid: (
        status if uuid == ble.STATUS_UUID else previous(uuid)
    )
    callbacks = {}

    async def subscribe(uuid, callback):
        if uuid == ble.STATUS_UUID and not status_route:
            raise BleakError("status unavailable")
        callbacks[uuid] = callback
        if uuid == ble.STATUS_UUID:
            callback(None, bytearray(b"before approval"))

    async def write(_uuid, raw, *, response):
        assert response
        await peer.async_write(raw)
        reply = peer.replies.get_nowait()
        frame = parse_incoming_frame(raw)
        if not frame.encrypted and frame.body[1] == 0x70:
            reply = ack
        route = ble.STATUS_UUID if status_route and len(peer.writes) > 1 else ble.RESPONSE_UUID
        if route in callbacks:
            callbacks[route](None, bytearray(reply))

    keys = SiLabsSigningKeys.generate()
    identity = CompanionIdentity(COMPANION_ID.hex(), keys.public_key.hex())
    with (
        patch.object(client, "start_notify", side_effect=subscribe),
        patch.object(client, "write_gatt_char", side_effect=write),
        patch.object(ble, "_connect", new=AsyncMock(return_value=client)),
    ):
        async with asyncio.timeout(1):
            result = await ble.async_pair_silabs(object(), "address", identity, keys)
    assert result.capabilities == {"probe_count": 4, "max_wireless_probes": 2}
    assert len(peer.writes) == 3
    client.disconnect.assert_awaited_once()


async def test_short_ack_persists_version_from_authenticated_capabilities_for_resume() -> None:
    peer = Peer(first_response_counter=28)
    exchange = SiLabsExchange(COMPANION_ID, "HA", SiLabsSigningKeys.generate())
    write = peer.async_write

    async def initial_pairing(raw: bytes) -> None:
        await write(raw)
        frame = parse_incoming_frame(raw)
        if frame.encrypted:
            old_reply = parse_incoming_frame(peer.replies.get_nowait())
            assert peer.cipher is not None
            peer.version = 10
            body = bytes((peer.version, 0x88)) + peer.capabilities
            await peer.replies.put(
                build_outgoing_frame(old_reply.sequence, peer.cipher.seal(body), encrypted=True)
            )
        elif frame.body[1] == 0x70:
            peer.replies.get_nowait()
            await peer.replies.put(b"\xf2")

    with patch.object(peer, "async_write", side_effect=initial_pairing):
        result = await pairing.async_pair_exchange(peer, exchange)
    assert result.message_version == result.credentials.message_version == 10
    assert await pairing.async_resume_exchange(peer, result.credentials) == result.capabilities


@pytest.mark.parametrize("damaged", [b"\x02", b"\x02\x02\x01\x01"])
async def test_damaged_capabilities_stop_pairing_with_a_reason_that_can_be_shown(damaged) -> None:
    peer = Peer()
    peer.capabilities = damaged
    with pytest.raises(SiLabsSecurityError, match="Appliance capabilities contain"):
        await pairing.async_pair_exchange(
            peer, SiLabsExchange(COMPANION_ID, "HA", SiLabsSigningKeys.generate())
        )
    peer = Peer()
    result = await pairing.async_pair_exchange(
        peer, SiLabsExchange(COMPANION_ID, "HA", SiLabsSigningKeys.generate())
    )
    peer.capabilities = damaged
    with pytest.raises(SiLabsSecurityError, match="Appliance capabilities contain"):
        await pairing.async_resume_exchange(peer, result.credentials)


async def test_stored_pairing_requires_authenticated_greeting() -> None:
    peer = Peer()
    result = await pairing.async_pair_exchange(
        peer, SiLabsExchange(COMPANION_ID, "HA", SiLabsSigningKeys.generate())
    )
    peer.writes.clear()
    peer.silent = True
    await peer.replies.put(build_outgoing_frame(5, b"\x0b\xf2"))
    await peer.replies.put(b"\xf2")
    with patch.object(pairing, "GREETING_INTERVAL", 0.05), pytest.raises(TimeoutError):
        await pairing.async_resume_exchange(peer, result.credentials)
    assert [parse_incoming_frame(raw).body[1] for raw in peer.writes] == [0x70] * 3


@pytest.mark.parametrize("tampered", [False, True])
async def test_ep_ack_without_authenticated_capabilities_cannot_pair(tampered: bool) -> None:
    peer = Peer()
    exchange = SiLabsExchange(COMPANION_ID, "HA", SiLabsSigningKeys.generate())
    original = peer.async_write

    async def write(raw: bytes) -> None:
        frame = parse_incoming_frame(raw)
        await original(raw)
        if frame.encrypted:
            assert exchange.state is ExchangeState.HANDSHAKING
            reply = peer.replies.get_nowait()
            await peer.replies.put(b"\xf2")
            if tampered:
                await peer.replies.put(reply[:-1] + bytes((reply[-1] ^ 1,)))
            else:
                await peer.replies.put(build_outgoing_frame(33, b"\x0b\x88"))
        elif frame.body[1] == 0x70:
            peer.replies.get_nowait()
            await peer.replies.put(b"\xf2")

    with (
        patch.object(peer, "async_write", side_effect=write),
        patch.object(pairing, "CAPABILITIES_TIMEOUT", 0.05),
        pytest.raises(SiLabsSecurityError if tampered else TimeoutError),
    ):
        await pairing.async_pair_exchange(peer, exchange)
    assert exchange.state is ExchangeState.CANCELLED and exchange.cipher is None


@pytest.mark.parametrize("properties", [{"read"}, {"notify"}, {"read", "notify"}])
async def test_real_bluetooth_entry_point_uses_properties_and_disconnects(
    properties: set[str],
) -> None:
    keys = SiLabsSigningKeys.generate()
    client = GattClient(Peer(), properties)
    identity = CompanionIdentity(COMPANION_ID.hex(), keys.public_key.hex())
    with patch.object(ble, "_connect", new=AsyncMock(return_value=client)):
        result = await ble.async_pair_silabs(
            object(), "address", identity, keys, progress_callback=Mock()
        )
    assert result.capabilities["probe_count"] == 4
    client.disconnect.assert_awaited_once()
    client.peer.writes.clear()
    with (
        patch.object(ble, "_connect", new=AsyncMock(return_value=client)),
        patch.object(ble, "PairingKeyStore") as storage,
    ):
        storage.return_value.async_load = AsyncMock(return_value=result.credentials)
        assert (await ble.async_reconnect_silabs(object(), "address", "ref", APPLIANCE_ID.hex()))[
            "probe_count"
        ] == 4
    assert len(client.peer.writes) == 2


async def test_real_bluetooth_pairing_succeeds_without_progress_callback() -> None:
    keys = SiLabsSigningKeys.generate()
    client = GattClient(Peer())
    identity = CompanionIdentity(COMPANION_ID.hex(), keys.public_key.hex())
    with patch.object(ble, "_connect", new=AsyncMock(return_value=client)):
        result = await ble.async_pair_silabs(object(), "address", identity, keys)
    assert result.capabilities["probe_count"] == 4
    client.disconnect.assert_awaited_once()


async def test_channel_rejects_bad_properties_and_can_fall_back_to_reads() -> None:
    client = GattClient(Peer())
    channel = ble.GattResponseChannel(client, ble.RESPONSE_UUID)
    for response in (None, SimpleNamespace(properties=set())):
        client.response = response
        with pytest.raises(ble.WeberBluetoothError):
            await channel.async_open()
    for command in (None, SimpleNamespace(properties=set())):
        client.command = command
        with pytest.raises(ble.WeberBluetoothError):
            await channel.async_write(b"ignored")
    client.response = SimpleNamespace(properties={"read", "notify"})
    client.start_notify.side_effect = BleakError("no notifications")
    await channel.async_open()
    client.response = SimpleNamespace(properties={"notify"})
    with pytest.raises(BleakError):
        await channel.async_open()


async def test_channel_drops_duplicate_frames_and_bounds_queue() -> None:
    client = GattClient(Peer())
    channel = ble.GattResponseChannel(client, ble.RESPONSE_UUID)
    await channel.async_open()
    assert client.start_notify.await_count == 0
    await client.peer.replies.put(b"a")
    assert await channel.async_receive() == b"a"
    await client.peer.replies.put(b"a")
    await client.peer.replies.put(b"b")
    with patch.object(ble.asyncio, "sleep", new=AsyncMock()):
        assert await channel.async_receive() == b"b"
    client.response = SimpleNamespace(properties={"notify"})
    await channel.async_open()
    assert client.callback is not None
    for _ in range(2):
        client.callback(None, bytearray(b"b"))
    client.callback(None, bytearray(b"c"))
    assert await channel.async_receive() == b"c"


async def test_notify_only_channel_waits_for_first_notification() -> None:
    client = GattClient(Peer(), {"notify"})
    channel = ble.GattResponseChannel(client, ble.RESPONSE_UUID)
    await channel.async_open()
    receive = asyncio.create_task(channel.async_receive())
    await asyncio.sleep(0)
    assert not receive.done()
    assert client.callback is not None
    client.callback(None, bytearray(b"arrived later"))
    assert await asyncio.wait_for(receive, timeout=1) == b"arrived later"


@pytest.mark.parametrize("operation", ["pair", "resume"])
@pytest.mark.parametrize(
    "failure", [ValueError("invalid"), BleakError("disconnected"), TimeoutError()]
)
async def test_bluetooth_wrappers_wrap_errors_and_cleanup(
    operation: str, failure: Exception
) -> None:
    keys = SiLabsSigningKeys.generate()
    client = GattClient(Peer())
    identity = CompanionIdentity(COMPANION_ID.hex(), keys.public_key.hex())
    with (
        patch.object(ble, "_connect", new=AsyncMock(side_effect=failure)),
        patch.object(ble, "PairingKeyStore") as storage,
    ):
        storage.return_value.async_load = AsyncMock(return_value=object())
        with pytest.raises(ble.WeberBluetoothError):
            if operation == "pair":
                await ble.async_pair_silabs(object(), "address", identity, keys)
            else:
                await ble.async_reconnect_silabs(object(), "address", "ref", APPLIANCE_ID.hex())
    with patch.object(ble, "_connect", new=AsyncMock(return_value=client)):
        with pytest.raises(ble.WeberBluetoothError):
            await ble.async_pair_silabs(
                object(), "address", CompanionIdentity(COMPANION_ID.hex(), "mismatch"), keys
            )


class LateApprovalClient(GattClient):
    """A read+notify appliance that answers only by notification, after approval.

    Reading the response characteristic while approval is pending fails, as the
    EP-series thermometer did in issue 59; the old receive path read at once and
    abandoned the request about 0.1 seconds after sending it.
    """

    def __init__(self, peer: Peer) -> None:
        super().__init__(peer, {"read", "notify"})
        self.read_gatt_char = AsyncMock(side_effect=BleakError("read not permitted"))

    async def write_gatt_char(self, _uuid: str, raw: bytes, *, response: bool) -> None:
        assert response
        await self.peer.async_write(raw)
        asyncio.get_running_loop().call_later(0.01, self.deliver)

    def deliver(self) -> None:
        assert self.callback is not None
        while not self.peer.replies.empty():
            self.callback(None, bytearray(self.peer.replies.get_nowait()))


async def test_pairing_waits_for_notified_approval_without_reading() -> None:
    keys = SiLabsSigningKeys.generate()
    client = LateApprovalClient(Peer())
    identity = CompanionIdentity(COMPANION_ID.hex(), keys.public_key.hex())
    connect = AsyncMock(return_value=client)
    with patch.object(ble, "_connect", new=connect):
        result = await ble.async_pair_silabs(object(), "address", identity, keys)
    assert result.capabilities["probe_count"] == 4
    client.read_gatt_char.assert_not_awaited()
    client.disconnect.assert_awaited_once()
    # The link-loss signal is wired to the connection, not only to the channel.
    connect.await_args.kwargs["disconnected_callback"](client)


async def test_notification_channel_falls_back_to_reads_only_without_notify() -> None:
    client = GattClient(Peer(), {"read", "notify"})
    client.start_notify.side_effect = BleakError("no notifications")
    channel = ble.GattResponseChannel(client, ble.RESPONSE_UUID)
    await channel.async_open()
    await client.peer.replies.put(b"polled")
    assert await channel.async_receive() == b"polled"


async def test_link_loss_ends_the_wait_but_keeps_queued_replies() -> None:
    client = GattClient(Peer(), {"notify"})
    link_lost = asyncio.Event()
    channel = ble.GattResponseChannel(client, ble.RESPONSE_UUID, link_lost)
    await channel.async_open()
    assert client.callback is not None
    receive = asyncio.create_task(channel.async_receive())
    await asyncio.sleep(0)
    link_lost.set()
    with pytest.raises(ble.WeberBluetoothError, match="closed the Bluetooth connection"):
        await asyncio.wait_for(receive, timeout=1)
    client.callback(None, bytearray(b"before the drop"))
    assert await channel.async_receive() == b"before the drop"
    with pytest.raises(ble.WeberBluetoothError, match="closed the Bluetooth connection"):
        await channel.async_receive()


@pytest.mark.parametrize("operation", ["pair", "resume"])
async def test_appliance_disconnect_while_waiting_is_reported(operation: str) -> None:
    keys = SiLabsSigningKeys.generate()
    peer = Peer()
    peer.silent = True
    client = GattClient(peer, {"notify"})
    identity = CompanionIdentity(COMPANION_ID.hex(), keys.public_key.hex())

    async def connect(*_args: object, **kwargs: object) -> GattClient:
        callback = kwargs["disconnected_callback"]
        assert callable(callback)
        asyncio.get_running_loop().call_later(0.01, callback, client)
        return client

    with (
        patch.object(ble, "_connect", new=connect),
        patch.object(ble, "PairingKeyStore") as storage,
    ):
        if operation == "pair":
            with pytest.raises(ble.WeberBluetoothError, match="closed the Bluetooth connection"):
                await ble.async_pair_silabs(object(), "address", identity, keys)
        else:
            peer_keys = SiLabsSigningKeys.generate()
            credentials = Mock(
                companion_id=COMPANION_ID,
                appliance_id=APPLIANCE_ID,
                keys=keys,
                peer_public_key=peer_keys.public_key,
                message_version=11,
            )
            storage.return_value.async_load = AsyncMock(return_value=credentials)
            with pytest.raises(ble.WeberBluetoothError, match="closed the Bluetooth connection"):
                await ble.async_reconnect_silabs(object(), "address", "ref", APPLIANCE_ID.hex())
    client.disconnect.assert_awaited_once()


async def test_abandoned_connection_attempt_does_not_mark_the_live_link_lost() -> None:
    keys = SiLabsSigningKeys.generate()
    client = LateApprovalClient(Peer())
    identity = CompanionIdentity(COMPANION_ID.hex(), keys.public_key.hex())

    async def connect(*_args: object, **kwargs: object) -> GattClient:
        callback = kwargs["disconnected_callback"]
        assert callable(callback)
        callback(object())  # The connector disconnecting a failed attempt.
        return client

    with patch.object(ble, "_connect", new=connect):
        result = await ble.async_pair_silabs(object(), "address", identity, keys)
    assert result.capabilities["probe_count"] == 4


async def test_polling_treats_failed_reads_as_no_answer_until_link_loss() -> None:
    client = GattClient(Peer(), {"read"})
    link_lost = asyncio.Event()
    channel = ble.GattResponseChannel(client, ble.RESPONSE_UUID, link_lost)
    await channel.async_open()
    client.read_gatt_char = AsyncMock(side_effect=[BleakError("pending"), TimeoutError(), b"late"])
    with patch.object(ble.asyncio, "sleep", new=AsyncMock()):
        assert await channel.async_receive() == b"late"
    client.read_gatt_char = AsyncMock(side_effect=BleakError("gone"))
    link_lost.set()
    with pytest.raises(ble.WeberBluetoothError, match="closed the Bluetooth connection"):
        await channel.async_receive()


async def test_link_loss_during_an_outstanding_read_ends_the_wait_at_once() -> None:
    client = GattClient(Peer(), {"read"})
    link_lost = asyncio.Event()
    channel = ble.GattResponseChannel(client, ble.RESPONSE_UUID, link_lost)
    await channel.async_open()
    started = asyncio.Event()

    async def hung_read(_uuid: str) -> bytes:
        started.set()
        await asyncio.Event().wait()
        return b"never"

    client.read_gatt_char = hung_read
    receive = asyncio.ensure_future(channel.async_receive())
    await started.wait()
    link_lost.set()
    with pytest.raises(ble.WeberBluetoothError, match="closed the Bluetooth connection"):
        await asyncio.wait_for(receive, 1)


async def test_a_read_failing_as_the_link_drops_reports_the_disconnect() -> None:
    client = GattClient(Peer(), {"read"})
    link_lost = asyncio.Event()
    channel = ble.GattResponseChannel(client, ble.RESPONSE_UUID, link_lost)
    await channel.async_open()

    async def failing_read(_uuid: str) -> bytes:
        link_lost.set()
        raise BleakError("gone")

    client.read_gatt_char = failing_read
    with pytest.raises(ble.WeberBluetoothError, match="closed the Bluetooth connection"):
        await channel.async_receive()


async def test_polling_fails_fast_when_the_response_characteristic_is_gone() -> None:
    client = GattClient(Peer(), {"read"})
    channel = ble.GattResponseChannel(client, ble.RESPONSE_UUID)
    await channel.async_open()
    client.read_gatt_char = AsyncMock(
        side_effect=BleakCharacteristicNotFoundError(ble.RESPONSE_UUID)
    )
    with pytest.raises(BleakCharacteristicNotFoundError):
        await channel.async_receive()
    assert client.read_gatt_char.await_count == 1


async def test_polling_still_takes_a_notification_from_a_failed_subscribe() -> None:
    client = GattClient(Peer(), {"read", "notify"})
    callbacks = []

    async def start_notify(_uuid: str, callback: object) -> None:
        callbacks.append(callback)
        raise TimeoutError

    client.start_notify = start_notify
    channel = ble.GattResponseChannel(client, ble.RESPONSE_UUID)
    await channel.async_open()
    client.read_gatt_char = AsyncMock(side_effect=BleakError("pending"))
    callbacks[0](None, bytearray(b"notified"))
    assert await channel.async_receive() == b"notified"
    assert client.read_gatt_char.await_count == 0


@pytest.mark.parametrize("delay", [59, 61])
def test_approval_time_starts_after_polling_baseline_and_write(delay):
    from tests_native.test_quiet_hub import _VirtualLoop

    async def scenario():
        peer = Peer()
        client = GattClient(peer)
        channel = ble.GattResponseChannel(client, ble.RESPONSE_UUID)
        await channel.async_open()
        read, write = client.read_gatt_char, client.write_gatt_char

        async def slow_read(uuid):
            if not peer.writes:
                await asyncio.sleep(10)
            return await read(uuid)

        async def slow_write(uuid, raw, *, response):
            if not peer.writes:
                await asyncio.sleep(10)
            await write(uuid, raw, response=response)
            if len(peer.writes) == 1:
                asyncio.get_running_loop().call_later(
                    delay, peer.replies.put_nowait, peer.replies.get_nowait()
                )

        client.read_gatt_char, client.write_gatt_char = slow_read, slow_write
        exchange = SiLabsExchange(COMPANION_ID, "HA", SiLabsSigningKeys.generate())
        if delay == 59:
            await pairing.async_pair_exchange(channel, exchange)
            assert exchange.state is ExchangeState.ACTIVE
        else:
            with pytest.raises(TimeoutError):
                await pairing.async_pair_exchange(channel, exchange)
            assert asyncio.get_running_loop().time() == 80
            assert len(peer.writes) == 1
            assert exchange.state is ExchangeState.CANCELLED

    with asyncio.Runner(loop_factory=_VirtualLoop) as runner:
        runner.run(scenario())


@pytest.mark.parametrize("phase", ["baseline", "write", "approval", "greeting", "capabilities"])
async def test_cancelling_pairing_cleans_up_without_repeating_the_request(phase):
    peer = Peer()
    client = GattClient(peer)
    channel = ble.GattResponseChannel(client, ble.RESPONSE_UUID)
    await channel.async_open()
    blocked = asyncio.Event()
    read, write = client.read_gatt_char, client.write_gatt_char

    async def pause():
        blocked.set()
        await asyncio.Future()

    async def read_phase(uuid):
        if not peer.writes and phase == "baseline":
            await pause()
        if len(peer.writes) == 1 and phase == "approval":
            await pause()
        return await read(uuid)

    async def write_phase(uuid, raw, *, response):
        if ("write", "greeting", "capabilities")[len(peer.writes)] == phase:
            await pause()
        await write(uuid, raw, response=response)

    client.read_gatt_char, client.write_gatt_char = read_phase, write_phase
    exchange = SiLabsExchange(COMPANION_ID, "HA", SiLabsSigningKeys.generate())
    task = asyncio.create_task(pairing.async_pair_exchange(channel, exchange))
    await asyncio.wait_for(blocked.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert exchange.cipher is None
    # At the capability read the peer has already authenticated.
    assert exchange.state is (
        ExchangeState.ACTIVE if phase == "capabilities" else ExchangeState.CANCELLED
    )
    assert (
        len(peer.writes)
        == {"baseline": 0, "write": 0, "approval": 1, "greeting": 1, "capabilities": 2}[phase]
    )


def test_request_preparation_and_version_retries_are_bounded():
    from tests_native.test_quiet_hub import _VirtualLoop

    async def scenario():
        peer = Peer()
        exchange = SiLabsExchange(COMPANION_ID, "HA", SiLabsSigningKeys.generate())

        async def stall(_):
            await asyncio.Future()

        with patch.object(peer, "async_write", side_effect=stall) as write:
            with pytest.raises(TimeoutError):
                await pairing.async_pair_exchange(peer, exchange)
            assert asyncio.get_running_loop().time() == 30
            write.assert_awaited_once()

        exchange = SiLabsExchange(COMPANION_ID, "HA", SiLabsSigningKeys.generate())
        receive = peer.async_receive

        async def delayed():
            await asyncio.sleep(31)
            return await receive()

        with (
            _refuse(peer, b"\x0a\x87\x00\x01\x00", then_version=10),
            patch.object(peer, "async_receive", side_effect=delayed),
            pytest.raises(TimeoutError),
        ):
            await pairing.async_pair_exchange(peer, exchange)
        assert asyncio.get_running_loop().time() == 90
        assert len(peer.writes) == 2

    with asyncio.Runner(loop_factory=_VirtualLoop) as runner:
        runner.run(scenario())


async def test_link_drop_while_waiting_for_approval_does_not_send_another_request():
    peer = Peer()
    peer.silent = True
    client = GattClient(peer, {"notify"})
    keys = SiLabsSigningKeys.generate()
    identity = CompanionIdentity(COMPANION_ID.hex(), keys.public_key.hex())
    connect = AsyncMock(return_value=client)
    with patch.object(ble, "_connect", connect):
        task = asyncio.create_task(ble.async_pair_silabs(object(), "address", identity, keys))
        async with asyncio.timeout(1):
            while not peer.writes:
                await asyncio.sleep(0)
            connect.await_args.kwargs["disconnected_callback"](client)
            with pytest.raises(ble.WeberBluetoothError, match="closed the Bluetooth connection"):
                await task
    assert len(peer.writes) == 1
    connect.assert_awaited_once()
    client.disconnect.assert_awaited_once()
