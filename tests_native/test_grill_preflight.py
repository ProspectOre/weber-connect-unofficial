"""The last report, rather than a completed read, governs each grill change."""

import asyncio
from unittest.mock import patch

import pytest

from custom_components.weber_connect.cook_commands import SetGrillTemperature, ShutDown
from custom_components.weber_connect.cook_controls import CookControlError
from tests_native.test_cloud_socket import tlv
from tests_native.test_cook_controls import (
    MANUAL_MODE,
    OVERRIDE,
    change_burner,
    change_grill,
    refused,
    repeat_report,
    simulate,
    simulated_grill,
)


def confirm(session, action):
    if action == "burner":
        return change_burner(session, 0, 6)
    if action == "temperature":
        return change_grill(session, 150)
    session.controls.prepare_shutdown()
    return session.controls.async_shut_down()


@pytest.mark.parametrize("action", ["temperature", "burner", "shutdown"])
@pytest.mark.parametrize("state", [0, 2, 9])
def test_later_appliance_state_vetoes_a_grill_change(action, state):
    hub = simulated_grill(mode=MANUAL_MODE if action == "burner" else 1)

    async def scenario(session):
        report = hub.report

        def stopped():
            hub.push(0x83, tlv(17, bytes([state])))
            report()

        with patch.object(hub, "report", stopped), pytest.raises(CookControlError):
            await confirm(session, action)

    simulate(hub, scenario, **OVERRIDE)
    assert hub.commands == []


@pytest.mark.parametrize("action", ["temperature", "burner", "shutdown"])
@pytest.mark.parametrize("same_tick", [False, True])
def test_even_matching_reports_still_veto_a_grill_change(action, same_tick):
    hub = simulated_grill(mode=MANUAL_MODE if action == "burner" else 1)

    async def scenario(session):
        with repeat_report(hub, 2, same_tick=same_tick):
            reason = "burner_unclear" if action == "burner" else "report_unclear"
            await refused(confirm(session, action), reason)

    simulate(hub, scenario, **OVERRIDE)
    assert not hub.commands


@pytest.mark.parametrize("second", [(141, 170), (141, 141), (113, 113), (113, 170)])
def test_a_second_report_cannot_redirect_the_chosen_burner(second):
    hub = simulated_grill(mode=MANUAL_MODE)

    async def scenario(session):
        report = hub.report

        def two_reports():
            report()
            hub.burners[0][4], hub.burners[1][4] = second
            report()

        with patch.object(hub, "report", two_reports), pytest.raises(CookControlError):
            await change_burner(session, 0, 6)

    simulate(hub, scenario, **OVERRIDE)
    assert hub.commands == []


@pytest.mark.parametrize("mode", [12, 200])
def test_shutdown_requires_a_recognized_cooking_mode(mode):
    hub = simulated_grill(mode=mode)

    async def scenario(session):
        await refused(confirm(session, "shutdown"), "shutdown_not_cooking")

    simulate(hub, scenario, **OVERRIDE)
    assert hub.commands == []


def test_close_forgets_preparations_and_support():
    hub = simulated_grill()

    async def scenario(session):
        controls = session.controls
        controls.prepare_shutdown()
        controls.prepare_burner_level(0, 6)
        controls.prepare_grill_temperature(180)
        assert controls.grill_limits() is not None
        controls.connection_closed()
        assert not controls.shutdown_prepared
        assert controls.prepared_burner_level(0) is None
        assert controls.prepared_grill_temperature() is None
        assert controls.grill_limits() is None
        assert not controls.burners_supported

    simulate(hub, scenario, **OVERRIDE)


@pytest.mark.parametrize("command", [SetGrillTemperature(1600), ShutDown()])
def test_two_seconds_is_already_too_old(command):
    hub = simulated_grill()

    async def scenario(session):
        await session.controls._async_current_report()
        assert session.controls.permits(command)
        await asyncio.sleep(2)
        assert not session.controls.permits(command)

    simulate(hub, scenario, **OVERRIDE)


@pytest.mark.parametrize("action", ["temperature", "burner", "shutdown"])
@pytest.mark.parametrize("delay", [1.99, 2, 3, 8])
def test_report_age_is_checked_again_at_the_socket(action, delay):
    hub = simulated_grill(mode=MANUAL_MODE if action == "burner" else 1)

    async def scenario(session):
        send = session.async_send_cook_command

        async def held(command):
            await asyncio.sleep(delay)
            await send(command)

        with patch.object(session, "async_send_cook_command", held):
            if delay < 2:
                await confirm(session, action)
            else:
                await refused(confirm(session, action), "grill_state_stale")

    simulate(hub, scenario, **OVERRIDE)
    assert len(hub.commands) == int(delay < 2)


@pytest.mark.parametrize("action", ["temperature", "burner", "shutdown"])
@pytest.mark.parametrize("interruption", ["stop", "replacement", "unclear"])
def test_new_evidence_between_calculation_and_send_vetoes_the_write(action, interruption):
    hub = simulated_grill(mode=MANUAL_MODE if action == "burner" else 1)

    async def scenario(session):
        send = session.async_send_cook_command

        async def changed(command):
            if interruption == "stop":
                hub.push(0x83, tlv(17, b"\x00"))
                hub.push(0x83, tlv(17, b"\x01"))
            elif interruption == "replacement":
                hub.report()
            else:
                session.controls.invalidate_report()
            await asyncio.sleep(0.01)
            await send(command)

        with (
            patch.object(session, "async_send_cook_command", changed),
            pytest.raises(CookControlError),
        ):
            await confirm(session, action)

    simulate(hub, scenario, **OVERRIDE)
    assert not hub.commands


@pytest.mark.parametrize("action", ["temperature", "burner", "shutdown"])
def test_heat_needs_a_recent_state_but_slow_answers_do_not_block_shutdown(action):
    hub = simulated_grill(mode=MANUAL_MODE if action == "burner" else 1)

    async def scenario(session):
        request = session.async_request_cook_report

        async def late():
            await asyncio.sleep(2)
            await request()

        with patch.object(session, "async_request_cook_report", late):
            if action == "shutdown":
                await confirm(session, action)
            else:
                await refused(confirm(session, action), "grill_state_stale")

    simulate(hub, scenario, **OVERRIDE)
    assert len(hub.commands) == int(action == "shutdown")


@pytest.mark.parametrize("clock", ["same", "missing", "older"])
def test_only_a_later_clock_can_confirm_a_clocked_change(clock):
    hub = simulated_grill()

    async def scenario(session):
        def earlier(_payload):
            hub.grill_target = 1500
            if clock == "missing":
                hub.push(0x80, tlv(1, (1500).to_bytes(2, "little")) + tlv(3, b"\x01"))
            else:
                hub.uptime -= 1 if clock == "same" else 2
                hub.report()
            hub.grill_target = 1200

        with patch.object(hub, "set_mode", earlier):
            await refused(change_grill(session, 150), "not_confirmed")

    simulate(hub, scenario, **OVERRIDE)
    assert len(hub.commands) == 1


@pytest.mark.parametrize("state", [b"", b"\x01\x00", b"\x00", b"\x03", b"\xff", None])
def test_a_stop_or_unclear_state_clears_pending_heat_choices(state):
    hub = simulated_grill()

    async def scenario(session):
        controls = session.controls
        controls.prepare_grill_temperature(150)
        controls.prepare_burner_level(0, 6)
        if state is None:
            hub.mode = 0
            hub.report()
        else:
            hub.push(0x83, tlv(17, state))
        await asyncio.sleep(0.1)
        assert controls.prepared_grill_temperature() is None
        assert controls.prepared_burner_level(0) is None

    simulate(hub, scenario, **OVERRIDE)
    assert not hub.commands


def test_a_connection_lost_at_the_write_cannot_carry_the_change():
    hub = simulated_grill()

    async def scenario(session):
        write = session._async_write

        async def disconnect(*args, **kwargs):
            if kwargs.get("command") is not None:
                session._hub_away = True
            return await write(*args, **kwargs)

        with patch.object(session, "_async_write", disconnect):
            await refused(change_grill(session, 150), "not_connected")

    simulate(hub, scenario, **OVERRIDE)
    assert not hub.commands


def test_a_partial_setting_neither_stops_the_cook_nor_renews_its_age():
    hub = simulated_grill()

    async def scenario(session):
        controls = session.controls
        controls.prepare_grill_temperature(150)
        controls.prepare_grill_temperature(150)
        hub.push(0x83, tlv(7, b"Patio"))
        await asyncio.sleep(0.1)
        await controls.async_confirm_grill_temperature()
        await asyncio.sleep(1)
        hub.push(0x83, tlv(7, b"Deck"))
        await asyncio.sleep(1)
        assert not controls.permits(SetGrillTemperature(1700))

    simulate(hub, scenario, **OVERRIDE)
    assert len(hub.commands) == 1


def test_recovering_readings_cannot_authorize_heat_until_the_clock_catches_up():
    hub = simulated_grill()
    hub.uptime = 100

    async def scenario(session):
        hub.uptime = 1
        hub.report()
        hub.report()
        await asyncio.sleep(0.1)
        await refused(change_grill(session, 150), "report_age_unknown")
        await refused(session.controls.async_start_timer(0, 5), "report_age_unknown")
        assert not hub.commands
        hub.uptime = 110
        await change_grill(session, 150)

    simulate(hub, scenario, **OVERRIDE)
    assert len(hub.commands) == 1


def test_a_reboot_ends_a_change_and_requires_new_capabilities():
    hub = simulated_grill()

    async def scenario(session):
        controls = session.controls
        push = hub.push

        def next_boot(kind, payload=b""):
            if kind == 0x80:
                payload = tlv(9, (2).to_bytes(4, "little")) + payload[6:]
            push(kind, payload)

        def reboot(_payload):
            hub.push = next_boot
            hub.grill_target = 1500
            hub.report()

        controls.prepare_shutdown()
        with patch.object(hub, "set_mode", reboot):
            await refused(change_grill(session, 150), "not_confirmed")
        assert not controls.shutdown_prepared
        assert not controls.reported.shutdown
        assert not controls.permits(SetGrillTemperature(1600))

    simulate(hub, scenario, **OVERRIDE)
    assert len(hub.commands) == 1
