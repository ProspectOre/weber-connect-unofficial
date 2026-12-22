"""End-to-end cloud telemetry and config-entry recovery contracts."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.weber_connect.const import (
    CONF_APPLIANCE_ID,
    CONF_CLOUD_PASSWORD,
    CONF_COMPANION_ID,
    CONF_MESSAGE_VERSION,
    DOMAIN,
)
from custom_components.weber_connect.weber_cloud_socket import (
    WeberCloudSession,
    encode_routed_message,
)
from tests_native.test_cloud_socket import APPLIANCE_ID, DEVICE_ID, tlv

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")


def _routed(type_value: int, payload: bytes = b"") -> bytes:
    return encode_routed_message(APPLIANCE_ID, DEVICE_ID, 7, type_value, payload)


def _probe_report(temperature_c: int) -> bytes:
    probe = tlv(1, b"\x00") + tlv(10, (temperature_c * 10).to_bytes(2, "little", signed=True))
    probe += tlv(12, b"\x02") + tlv(19, b"\x01")
    return _routed(0x80, tlv(4, probe))


def _connected_status() -> bytes:
    return _routed(0x83, tlv(4, b"\x03") + tlv(15, b"\x02"))


class _ScriptedConnection:
    """An in-memory relay socket which delivers only its scripted frames."""

    def __init__(self, frames: Sequence[bytes]) -> None:
        self.frames = list(frames)
        self.sent: list[bytes] = []
        self.closed = False
        self._never = asyncio.Event()

    async def send(self, frame: bytes) -> None:
        self.sent.append(frame)

    async def recv(self) -> bytes:
        if self.frames:
            return self.frames.pop(0)
        await self._never.wait()
        raise AssertionError("the scripted relay intentionally remains quiet")

    async def close(self) -> None:
        self.closed = True


class _ScriptedCloudClient:
    """Cloud client stub that records ordinary wake requests without networking."""

    def __init__(self, config: object) -> None:
        self.config = config
        self.messaging_host = "messaging.example.invalid"
        self.user_agent = "Weber-end-to-end-test"

    def token(self) -> str:
        return "test-token"

    def token_needs_refresh(self) -> bool:
        return False

    def wake_messaging(self, _appliance_id: str) -> None:
        return None

    def close(self) -> None:
        return None


async def _wait_for_state(hass, entity_id: str, expected: str) -> None:
    async def wait() -> None:
        while hass.states.get(entity_id) is None or hass.states.get(entity_id).state != expected:
            await asyncio.sleep(0.02)

    await asyncio.wait_for(wait(), timeout=5)


async def test_quiet_relay_expires_probe_recovers_and_reloads_same_entry(hass) -> None:
    address = "AA:BB:CC:DD:EE:FF"
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Connect Smart Grilling Hub",
        unique_id=address,
        data={
            "address": address,
            CONF_COMPANION_ID: DEVICE_ID,
            CONF_CLOUD_PASSWORD: "test-password",
            CONF_APPLIANCE_ID: APPLIANCE_ID,
            CONF_MESSAGE_VERSION: 10,
        },
    )
    entry.add_to_hass(hass)
    original_entry_id = entry.entry_id

    silent_relay = _ScriptedConnection([_connected_status(), _probe_report(25)])
    recovered_relay = _ScriptedConnection([_connected_status(), _probe_report(26)])
    reloaded_relay = _ScriptedConnection([_connected_status(), _probe_report(27)])
    connect = AsyncMock(side_effect=[silent_relay, recovered_relay, reloaded_relay])

    with (
        patch(
            "custom_components.weber_connect.coordinator.WeberCloudClient",
            _ScriptedCloudClient,
        ),
        patch("custom_components.weber_connect.weber_cloud_socket.connect", connect),
        patch("custom_components.weber_connect.weber_cloud_socket.CLOUD_READING_MAX_AGE", 0.5),
        patch("custom_components.weber_connect.weber_cloud_socket.STATUS_INTERVAL", 1.0),
        patch("custom_components.weber_connect.coordinator.CLOUD_READING_MAX_AGE", 0.5),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)

        registry = er.async_get(hass)
        probe_entity = next(
            entity
            for entity in er.async_entries_for_config_entry(registry, entry.entry_id)
            if entity.unique_id == f"{address}_probe_1_temperature"
        )
        reading_status_entity = next(
            entity
            for entity in er.async_entries_for_config_entry(registry, entry.entry_id)
            if entity.unique_id == f"{address}_probe_1_reading_status"
        )
        await _wait_for_state(hass, probe_entity.entity_id, "25.0")
        original_entity_ids = {
            entity.unique_id: entity.entity_id
            for entity in er.async_entries_for_config_entry(registry, entry.entry_id)
        }
        await _wait_for_state(hass, probe_entity.entity_id, "unknown")
        assert hass.states.get(reading_status_entity.entity_id).state == "connection_lost"
        assert silent_relay.closed is False

        await _wait_for_state(hass, probe_entity.entity_id, "26.0")
        assert connect.await_count == 2
        assert entry.state.name == "LOADED"

        assert await hass.config_entries.async_reload(entry.entry_id)
        await _wait_for_state(hass, probe_entity.entity_id, "27.0")

        assert entry.entry_id == original_entry_id
        assert entry.state.name == "LOADED"
        assert connect.await_count == 3
        assert {
            entity.unique_id: entity.entity_id
            for entity in er.async_entries_for_config_entry(registry, entry.entry_id)
        } == original_entity_ids

        coordinator = entry.runtime_data.coordinator
        session: WeberCloudSession = coordinator.cloud_session
        assert coordinator.data["connected"] is True
        assert coordinator.data["probe_1_temperature"] == 27.0
        assert session.received_cook_statuses == 1
        assert silent_relay.closed is True
        assert recovered_relay.closed is True
        assert not reloaded_relay.closed


@pytest.mark.parametrize("registered_before_upgrade", [False, True])
async def test_last_update_sensor_is_opt_in_and_keeps_an_existing_choice(
    hass, registered_before_upgrade: bool
) -> None:
    address = "AA:BB:CC:DD:EE:FF"
    unique_id = f"{address}_last_successful_update"
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Connect Smart Grilling Hub",
        unique_id=address,
        data={
            "address": address,
            CONF_COMPANION_ID: DEVICE_ID,
            CONF_CLOUD_PASSWORD: "test-password",
            CONF_APPLIANCE_ID: APPLIANCE_ID,
            CONF_MESSAGE_VERSION: 10,
        },
    )
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    if registered_before_upgrade:
        registry.async_get_or_create("sensor", DOMAIN, unique_id, config_entry=entry)

    relay = _ScriptedConnection([_connected_status(), _probe_report(25)])
    with (
        patch(
            "custom_components.weber_connect.coordinator.WeberCloudClient",
            _ScriptedCloudClient,
        ),
        patch(
            "custom_components.weber_connect.weber_cloud_socket.connect",
            AsyncMock(return_value=relay),
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        probe_id = registry.async_get_entity_id("sensor", DOMAIN, f"{address}_probe_1_temperature")
        await _wait_for_state(hass, probe_id, "25.0")

        entity_id = registry.async_get_entity_id("sensor", DOMAIN, unique_id)
        disabled_by = registry.async_get(entity_id).disabled_by
        if registered_before_upgrade:
            assert disabled_by is None
            assert hass.states.get(entity_id) is not None
        else:
            assert disabled_by is er.RegistryEntryDisabler.INTEGRATION
            assert hass.states.get(entity_id) is None
        assert await hass.config_entries.async_unload(entry.entry_id)
