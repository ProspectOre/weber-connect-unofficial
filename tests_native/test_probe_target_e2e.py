"""Probe targets from a simulated grill through to Home Assistant sensors."""

from __future__ import annotations

import asyncio
import struct
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.helpers import entity_registry as er

from custom_components.weber_connect.const import (
    CONF_APPLIANCE_ID,
    CONF_CLOUD_PASSWORD,
    CONF_COMPANION_ID,
    CONF_MESSAGE_VERSION,
    DOMAIN,
)
from custom_components.weber_connect.weber_cloud_socket import (
    decode_routed_message,
    encode_routed_message,
)
from tests_native.ha_testing import MockConfigEntry
from tests_native.test_cloud_recovery_e2e import _ScriptedCloudClient, _wait_for_state
from tests_native.test_cloud_socket import APPLIANCE_ID, DEVICE_ID, tlv

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")
ADDRESS = "AA:BB:CC:DD:EE:FF"
MODULE = "custom_components.weber_connect"


class _Grill:
    """A grill with two probes whose first answers about targets go wrong."""

    def __init__(self, version: int, faults: list[str], names_program: bool) -> None:
        self.version = version
        self.faults = faults
        self.names_program = names_program
        self.frames: asyncio.Queue[bytes] = asyncio.Queue()
        self.target_reads = 0
        self.closed = False

    def push(self, kind: int, payload: bytes = b"") -> None:
        self.frames.put_nowait(
            encode_routed_message(
                APPLIANCE_ID, DEVICE_ID, 7, kind, payload, message_version=self.version
            )
        )

    def report(self) -> None:
        payload = b""
        for slot in (0, 1):
            row = tlv(1, bytes([slot])) + tlv(2, b"\x01")
            if self.names_program:
                row += tlv(3, bytes(16))
            row += tlv(4, b"\x01") + tlv(7, b"\x02") + tlv(10, (700).to_bytes(2, "little"))
            payload += tlv(4, row + tlv(12, b"\x05") + tlv(19, b"\x01"))
        self.push(0x80, payload)

    async def send(self, frame: bytes) -> None:
        message = decode_routed_message(frame)
        if message.type_value == 0x05:
            self.report()
        elif message.type_value == 0x07:
            if self.faults[:1] == ["refused before status"]:
                return  # Still open when the refusal arrives.
            self.push(0x83, tlv(4, b"\x03") + tlv(15, b"\x02"))
        elif message.type_value == 0x0B:
            self.target_reads += 1
            fault = self.faults.pop(0) if self.faults else None
            if fault == "refused":
                self.push(0x87, b"\x01")
            elif fault == "refused before status":
                self.push(0x87, b"\x01")
                self.push(0x83, tlv(4, b"\x03") + tlv(15, b"\x02"))
            elif fault == "unreadable":
                self.push(0x86, b"\x01")
            elif fault != "lost":
                self.push(0x86, message.payload + self.program(message.payload[1]))

    def program(self, slot: int) -> bytes:
        """A target set by hand: 93.3 degrees on probe 1 and 95 on probe 2."""

        wide = self.version >= 11
        count = "<H" if wide else "<B"
        data = bytes(16) + struct.pack("<I" if wide else "<B", 1) + b"\x05Alert\x00"
        data += struct.pack(count, 1) + struct.pack(count, 2) + struct.pack("<IhB", 0, -32768, 1)
        data += struct.pack("<iB", (933, 950)[slot], 3) + b"\x02"
        data += b"\x00" if self.version >= 10 else b""
        return data + struct.pack(count, 0)

    async def recv(self) -> bytes:
        return await self.frames.get()

    async def close(self) -> None:
        self.closed = True


@pytest.mark.parametrize(
    ("version", "faults", "names_program"),
    [
        (10, [], True),
        (11, [], True),
        (12, [], True),
        (10, [], False),
        (10, ["lost", "lost"], True),
        (10, ["unreadable"], True),
        (10, ["refused"], True),
        (10, ["refused", "refused"], True),
        (10, ["refused before status", "refused"], True),
        (11, ["refused", "refused", "lost", "unreadable"], True),
    ],
)
async def test_targets_set_in_the_weber_app_reach_home_assistant(
    hass, version: int, faults: list[str], names_program: bool
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Searwood",
        unique_id=ADDRESS,
        data={
            "address": ADDRESS,
            CONF_COMPANION_ID: DEVICE_ID,
            CONF_CLOUD_PASSWORD: "test-password",
            CONF_APPLIANCE_ID: APPLIANCE_ID,
            CONF_MESSAGE_VERSION: 10,
        },
    )
    entry.add_to_hass(hass)
    grill = _Grill(version, list(faults), names_program)
    connect = AsyncMock(return_value=grill)
    with (
        patch(f"{MODULE}.coordinator.WeberCloudClient", _ScriptedCloudClient),
        patch(f"{MODULE}.weber_cloud_socket.connect", connect),
        patch(f"{MODULE}.weber_cloud_socket.STATUS_INTERVAL", 0.05),
        patch(f"{MODULE}.weber_cloud_socket.WeberCloudSession.async_space_sends", AsyncMock()),
        patch(f"{MODULE}.probe_targets.READ_WINDOW_SECONDS", 0.2),
        patch(f"{MODULE}.probe_targets.RECHECK_SECONDS", 0.1),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        registry = er.async_get(hass)
        targets: dict[str, str] = {}
        for number, expected in ((1, "93.3"), (2, "95.0")):
            entity_id = None
            async with asyncio.timeout(5):
                while entity_id is None:  # The sensor appears with its first target.
                    await asyncio.sleep(0.02)
                    entity_id = registry.async_get_entity_id(
                        "sensor", DOMAIN, f"{ADDRESS}_probe_{number}_target_temperature"
                    )
            await _wait_for_state(hass, entity_id, expected)
            targets[entity_id] = expected
        assert not grill.faults
        # Later failures must not take a target away again.
        grill.faults = ["refused", "lost", "unreadable", "refused"]
        async with asyncio.timeout(5):
            while grill.faults:
                await asyncio.sleep(0.02)
                assert {name: hass.states.get(name).state for name in targets} == targets
        # A grill that starts up badly must not cost the temperature stream.
        assert connect.await_count == 1 and not grill.closed
        assert await hass.config_entries.async_unload(entry.entry_id)
