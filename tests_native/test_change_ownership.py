"""A request either owns a change immediately, or does not send anything."""

import asyncio

import pytest

from custom_components.weber_connect.cook_controls import CookControlError
from tests_native.test_cook_controls import (
    ACTIVE,
    GUIDED,
    MANUAL_MODE,
    OVERRIDE,
    SimulatedHub,
    kinds,
    refused,
    simulate,
    simulated_grill,
)


def test_concurrent_change_fails_without_waiting_for_the_first():
    hub = SimulatedHub()
    hub.ignored = {2}

    async def scenario(session):
        first = asyncio.create_task(session.controls.async_start_timer(0, 5))
        await asyncio.sleep(1)
        await refused(session.controls.async_start_timer(1, 10), "change_busy")
        assert not first.done()
        await refused(first, "not_confirmed")

    simulate(hub, scenario)
    assert kinds(hub) == [2]


@pytest.mark.parametrize("burner", [False, True])
def test_conflicting_preparations_cannot_be_confirmed(burner):
    hub = simulated_grill(mode=MANUAL_MODE if burner else 1)

    async def scenario(session):
        controls = session.controls
        if burner:
            controls.prepare_burner_level(0, 6)
            controls.prepare_burner_level(1, 7)
            action = controls.async_confirm_burner_level
        else:
            controls.prepare_grill_temperature(180)
            controls.prepare_grill_temperature(200)
            action = controls.async_confirm_grill_temperature
        with pytest.raises(CookControlError, match="choice_changed"):
            await action()
        await asyncio.sleep(2)
        await action()
        assert hub.burners[1][4] == 170 if burner else hub.grill_target == 2000
        with pytest.raises(CookControlError, match="not_prepared"):
            await action()

    simulate(hub, scenario, **OVERRIDE)
    assert kinds(hub) == [0x0C]


def test_repeating_a_new_choice_does_not_shorten_its_review():
    hub = simulated_grill()

    async def scenario(session):
        controls = session.controls
        controls.prepare_grill_temperature(180)
        controls.prepare_grill_temperature(200)
        controls.prepare_grill_temperature(200)
        await refused(controls.async_confirm_grill_temperature(), "choice_changed")
        await asyncio.sleep(61)
        # An expired choice needs no review of its replacement.
        controls.prepare_grill_temperature(150)
        await controls.async_confirm_grill_temperature()

    simulate(hub, scenario, **OVERRIDE)
    assert (kinds(hub), hub.grill_target) == ([0x0C], 1500)


def test_new_unrelated_probe_read_cannot_abort_timer_confirmation():
    hub = SimulatedHub()
    hub.refused = {0x0B}
    apply = hub.apply

    def delayed_timer(kind, payload):
        hub.probes[1].update(state=ACTIVE, program=GUIDED, plan=2, temperature=300)
        hub.report()
        asyncio.get_running_loop().call_later(6, apply, kind, payload)

    hub.apply = delayed_timer

    async def scenario(session):
        await session.controls.async_start_timer(0, 5)
        assert 0x0B not in hub.reads
        await asyncio.sleep(15)
        assert 0x0B in hub.reads

    simulate(hub, scenario)
    assert kinds(hub) == [2]


def test_double_confirm_sends_the_prepared_choice_only_once():
    hub = simulated_grill()

    async def scenario(session):
        controls = session.controls
        controls.prepare_grill_temperature(150)
        first, second = await asyncio.gather(
            controls.async_confirm_grill_temperature(),
            controls.async_confirm_grill_temperature(),
            return_exceptions=True,
        )
        assert first is None
        assert isinstance(second, CookControlError) and second.reason == "change_busy"
        await refused(controls.async_confirm_grill_temperature(), "grill_temperature_not_prepared")

    simulate(hub, scenario, **OVERRIDE)
    assert kinds(hub) == [0x0C]
