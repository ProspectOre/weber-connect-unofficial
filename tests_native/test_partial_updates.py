"""Partial reports update only already-reported state without renewing cook freshness."""

import asyncio

from custom_components.weber_connect import weber_cloud_socket as socket
from tests_native.test_cloud_socket import (
    APPLIANCE_ID,
    FakeCloudClient,
    FakeConnection,
    FakeHass,
    tlv,
)
from tests_native.test_coordinator import _coordinator
from tests_native.test_probe_targets import program_frame
from tests_native.test_program_socket import active_probe, message


async def test_program_and_settings_publish_without_another_cook_report():
    connection = FakeConnection(
        [
            message(0x88),  # Answer the subscription before the program request.
            message(0x80, active_probe()),
            message(0x86, program_frame()),
            message(0x83, tlv(6, b"\x01")),
        ]
    )
    session = socket.WeberCloudSession(FakeHass(), FakeCloudClient(), APPLIANCE_ID, send_spacing=0)
    session._connection = connection
    cooks, partials, errors = [], [], []
    done = asyncio.Event()

    def partial(status):
        partials.append(status)
        if len(partials) == 2:
            done.set()

    session.partial_callback = partial

    def error(message):
        errors.append(message)
        done.set()

    task = asyncio.create_task(session.async_run(cooks.append, error))
    try:
        await asyncio.wait_for(done.wait(), 1)
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    assert not errors
    assert len(cooks) == 1
    assert cooks[0]["probes"][0]["target_temperature_c"] is None
    assert partials[0]["probes"][0]["target_temperature_c"] == 50
    assert partials[1]["probes"][0]["target_temperature_c"] == 50
    assert partials[1]["temperature_unit"] == "fahrenheit"


async def test_partial_publication_does_not_extend_expiry_or_count_as_cook(hass):
    coordinator, _transport = _coordinator(hass, cloud=True)
    coordinator._async_status({"probes": [{"probe_number": 1, "probe_temp_c": 42}]})
    expiry = coordinator._reading_expiry
    updated = coordinator.last_successful_update
    coordinator._async_partial_status(
        {"probes": [{"probe_number": 1, "probe_temp_c": 42, "target_temperature_c": 50}]}
    )
    assert coordinator.data["probe_1_target_temperature"] == 50
    assert coordinator._reading_expiry is expiry
    assert coordinator.last_successful_update == updated
    assert coordinator.successful_updates == 1
    coordinator._async_expire_readings()
    coordinator._async_partial_status(
        {"probes": [{"probe_number": 1, "probe_temp_c": 42, "target_temperature_c": 50}]}
    )
    assert coordinator.data["probe_1_target_temperature"] is None


async def test_partial_publication_waits_for_a_cook_report_after_a_failure(hass):
    coordinator, _transport = _coordinator(hass, cloud=True)
    status = {"probes": [{"probe_number": 1, "probe_temp_c": 42, "target_temperature_c": 50}]}
    coordinator._async_status(status)
    coordinator._async_error("failed")
    coordinator._async_partial_status(status)
    assert coordinator.data["reading_status"] == "reconnecting"
    assert coordinator.data["probe_1_target_temperature"] is None
    coordinator._async_status(status)
    assert coordinator.data["probe_1_target_temperature"] == 50


async def test_partial_updates_cannot_create_or_revive_a_cook():
    session = socket.WeberCloudSession(FakeHass(), FakeCloudClient(), APPLIANCE_ID)
    published = []
    session.partial_callback = published.append
    session._publish_partial()
    session._partial_cook_status = {"probes": []}
    session._publish_partial()
    session._partial_cook_at = asyncio.get_running_loop().time() - 31
    session._publish_partial()
    assert published == []


async def test_an_update_that_cannot_be_published_keeps_the_socket(caplog):
    session = socket.WeberCloudSession(FakeHass(), FakeCloudClient(), APPLIANCE_ID)

    def broken(_status):
        raise ValueError("entity")

    session.partial_callback = broken
    connection = FakeConnection(
        [
            message(0x80, active_probe()),
            message(0x83, tlv(6, b"\x01")),
            message(0x80, active_probe(state=0)),
        ]
    )
    await session._async_receive_status(connection)
    assert (await session._async_receive_status(connection))["temperature_unit"] == "fahrenheit"
    assert "Could not publish" in caplog.text


async def test_same_tick_and_delayed_cook_do_not_renew_expiry(hass):
    coordinator, transport = _coordinator(hass, cloud=True)
    received_at = hass.loop.time() - 5
    transport.cook_received_at = received_at
    coordinator._async_status({"probes": []})
    expiry = coordinator._reading_expiry
    updated = coordinator.last_successful_update
    coordinator._async_status({"probes": [], "cook_mode": "grill"})
    assert coordinator._reading_expiry is expiry
    assert coordinator.last_successful_update == updated
    assert coordinator.successful_updates == 1
    transport.cook_received_at = hass.loop.time() - 31
    coordinator._async_status({"probes": [], "cook_mode": "manual"})
    assert coordinator._reading_expiry is expiry
    assert coordinator.data["cook_mode"] == "grill"


async def test_program_reply_schedules_next_probe_without_waiting_for_another_cook():
    connection = FakeConnection([message(0x86, program_frame()), message(0x80, active_probe())])
    session = socket.WeberCloudSession(FakeHass(), FakeCloudClient(), APPLIANCE_ID)
    await session._async_receive_status(connection)
    assert session._target_read_due
