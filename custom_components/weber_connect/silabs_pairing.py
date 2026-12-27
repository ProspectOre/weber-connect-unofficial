"""Bounded SiLabs pairing, authenticated reconnect and capability negotiation."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Protocol, cast

from .capabilities import parse_capabilities
from .models import PairingResult
from .pairing_storage import SiLabsCredentials
from .saber_frames import parse_tlv
from .silabs_frames import parse_incoming_frame
from .silabs_secure import (
    HANDSHAKE_SUCCESS,
    PAIRING_REQUIRED,
    PAIRING_RESPONSE,
    ExchangeState,
    SiLabsDecryptionError,
    SiLabsExchange,
    SiLabsSecurityError,
)
from .support import SupportEvent

_LOGGER = logging.getLogger(__name__)

MAX_RESPONSES = 128
REQUEST_TIMEOUT = 30.0
GREETING_INTERVAL = 10.0
MAX_GREETINGS = 3
CAPABILITIES_TIMEOUT = 10.0
INCOMING_CAPABILITIES = 0x88
ERROR_RESPONSE = 0x87
UNSUPPORTED_VERSION = b"\x00"


class PairingForgottenError(SiLabsSecurityError):
    """The controller asked for a new pairing instead of a greeting."""


class SiLabsChannel(Protocol):
    async def async_write(self, data: bytes) -> None: ...

    async def async_receive(self) -> bytes: ...


@dataclass(frozen=True, slots=True)
class SiLabsPairingResult(PairingResult):
    credentials: SiLabsCredentials = field(repr=False)
    capabilities: dict[str, int]


async def _receive(
    channel: SiLabsChannel, accept: Callable[[bytes], bool], timeout: float
) -> bytes:
    async with asyncio.timeout(timeout):
        for _ in range(MAX_RESPONSES):
            frame = await channel.async_receive()
            if accept(frame):
                return frame
    raise SiLabsSecurityError("Too many unrelated SiLabs responses.")


async def async_negotiate(
    channel: SiLabsChannel,
    exchange: SiLabsExchange,
    sequence: int,
    *,
    fresh_pairing: bool = False,
    progress_callback: Callable[[SupportEvent], None] | None = None,
) -> dict[str, int]:
    """Prove possession of paired keys before decoding capability responses."""

    _LOGGER.debug("Waiting for SiLabs authenticated handshake")
    failure: SiLabsSecurityError | None = None

    # A short EP acknowledgement can prompt the encrypted capabilities read.
    # It cannot authenticate the peer or supply a negotiated version.
    def handshake(raw: bytes) -> bool:
        nonlocal failure
        if raw == bytes((HANDSHAKE_SUCCESS,)):
            return fresh_pairing
        frame = parse_incoming_frame(raw)
        if frame.encrypted:
            try:
                return exchange.accept_handshake(raw, ignore_unrelated=True) is not None
            except SiLabsDecryptionError as exc:
                # The controller may still be using an earlier session. Another
                # greeting starts a new one, so this only explains a failure.
                failure = failure or exc
                return False
        if len(frame.body) == 2 and frame.body[1] == PAIRING_REQUIRED:
            # This reply is not authenticated, so it only explains a failure.
            failure = PairingForgottenError(
                "The controller no longer recognizes this pairing. Pair it again."
            )
        return fresh_pairing and frame.body == bytes((exchange.message_version, HANDSHAKE_SUCCESS))

    # A controller that is busy or wants a new greeting answers a later one.
    greetings = 0
    while True:
        await channel.async_write(exchange.handshake_greeting(sequence))
        sequence += 1
        greetings += 1
        if progress_callback is not None and greetings == 1:
            progress_callback(SupportEvent.HANDSHAKE)
        try:
            await _receive(channel, handshake, GREETING_INTERVAL)
            break
        except TimeoutError:
            if greetings < MAX_GREETINGS and not isinstance(failure, PairingForgottenError):
                continue
            if failure is not None:
                raise failure from None
            raise
    _LOGGER.debug("SiLabs greeting answered, requesting authenticated capabilities")
    async with asyncio.timeout(CAPABILITIES_TIMEOUT):
        await channel.async_write(exchange.capabilities_request(sequence))
        if progress_callback is not None:
            progress_callback(SupportEvent.CAPABILITIES)
        capabilities: dict[str, int] = {}

        def accept(raw: bytes) -> bool:
            nonlocal capabilities
            if raw == bytes((HANDSHAKE_SUCCESS,)):
                return False
            frame = parse_incoming_frame(raw)
            if not frame.encrypted:
                return False
            body = exchange.authenticated_body(raw)
            if len(body) < 2:
                raise SiLabsSecurityError("Authenticated SiLabs message is incomplete.")
            if body[1] != INCOMING_CAPABILITIES:
                return False
            if not 5 <= body[0] <= exchange.message_version:
                raise SiLabsSecurityError("SiLabs capabilities use an unsupported message version.")
            try:
                capabilities = parse_capabilities(body[2:])
            except ValueError as exc:
                raise SiLabsSecurityError(str(exc)) from exc
            exchange.message_version = body[0]
            exchange.state = ExchangeState.ACTIVE
            return True

        await _receive(channel, accept, CAPABILITIES_TIMEOUT)
    return capabilities


async def async_pair_exchange(
    channel: SiLabsChannel,
    exchange: SiLabsExchange,
    *,
    confirmation_timeout: float = 60.0,
    progress_callback: Callable[[SupportEvent], None] | None = None,
) -> SiLabsPairingResult:
    """Execute the app's request/confirmation/secure-greeting/capability flow."""

    try:
        async with asyncio.timeout(REQUEST_TIMEOUT) as deadline:
            request = exchange.pairing_request(1)
            sequence = 1
            while True:
                await channel.async_write(request)
                if sequence == 1:
                    # The polling baseline and write precede the device prompt.
                    # Version retries share the first prompt's approval window.
                    deadline.reschedule(asyncio.get_running_loop().time() + confirmation_timeout)
                if progress_callback is not None:
                    progress_callback(SupportEvent.REQUESTED)

                # The controller owns the incoming counter. Match the message
                # type to the one outstanding request on this connection.
                def accept(raw: bytes) -> bool:
                    frame = parse_incoming_frame(raw)
                    if frame.encrypted or len(frame.body) < 2:
                        return False
                    if frame.body[1] == ERROR_RESPONSE:
                        # Any other error leaves the request waiting for approval.
                        return parse_tlv(frame.body[2:]).get(0) == [UNSUPPORTED_VERSION]
                    return frame.body[1] == PAIRING_RESPONSE

                _LOGGER.debug("Waiting for SiLabs physical pairing response")
                raw = await _receive(channel, accept, confirmation_timeout)
                body = parse_incoming_frame(raw).body
                if body[1] == ERROR_RESPONSE:
                    sequence += 1
                    request = exchange.retry_version(body[0], sequence)
                    continue
                exchange.pairing_response(raw)
                _LOGGER.debug("SiLabs pairing response decoded: %s", exchange.state.value)
                break
        if exchange.state is not ExchangeState.PAIRED:
            raise SiLabsSecurityError(f"SiLabs pairing was {exchange.state.value}.")
        if progress_callback is not None:
            progress_callback(SupportEvent.CONFIRMED)
        capabilities = await async_negotiate(
            channel, exchange, sequence + 1, fresh_pairing=True, progress_callback=progress_callback
        )
        appliance_id = cast(bytes, exchange.appliance_id)
        peer_key = cast(bytes, exchange.appliance_public_key)
        credentials = SiLabsCredentials(
            exchange.companion_id,
            appliance_id,
            exchange.keys,
            peer_key,
            exchange.message_version,
        )
        return SiLabsPairingResult(
            exchange.message_version, appliance_id.hex(), credentials, capabilities
        )
    finally:
        exchange.cancel()


async def async_resume_exchange(
    channel: SiLabsChannel, credentials: SiLabsCredentials
) -> dict[str, int]:
    credentials.validate()
    exchange = SiLabsExchange(credentials.companion_id, "Home Assistant", credentials.keys)
    exchange.restore(
        credentials.appliance_id, credentials.peer_public_key, credentials.message_version
    )
    try:
        return await async_negotiate(channel, exchange, 1)
    finally:
        exchange.cancel()
