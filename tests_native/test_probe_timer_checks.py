"""Regression checks for probe replacement, bounds and timer confirmation."""

import asyncio

import pytest

from custom_components.weber_connect.capabilities import TemperatureLimits
from custom_components.weber_connect.cook_controls import CookControlError
from tests_native.test_cook_commands import limit
from tests_native.test_cook_controls import ACTIVE, GUIDED, SimulatedHub, kinds, simulate


async def refusal_reason(change):
    try:
        await change
    except CookControlError as exc:
        return exc.reason
    return None


@pytest.mark.parametrize("change", ["hot", "unplugged", "limits", "guided"])
def test_probe_replacement_rechecks_after_removing_old_target(change):
    hub = SimulatedHub()
    hub.probes[0].update(state=ACTIVE, plan=1, temperature=590)
    reasons = []

    async def scenario(session):
        original = hub.session

        def remove_then_change(action, *args):
            original(action, *args)
            if action != 4:
                return
            if change == "hot":
                hub.probes[0]["temperature"] = 610
            elif change == "unplugged":
                hub.probes[0]["temperature"] = None
            elif change == "limits":
                hub.push(0x88, limit(100, 500))
            else:
                hub.report()
                hub.probes[0].update(state=ACTIVE, program=GUIDED, plan=3)
                hub.report()

        hub.session = remove_then_change
        reasons.append(await refusal_reason(session.controls.async_set_probe_target(0, 60)))

    simulate(hub, scenario)
    assert kinds(hub) == [0x01]
    assert reasons == ["target_not_replaced"]


def test_probe_with_disjoint_reported_limits_cannot_be_set():
    hub = SimulatedHub()
    hub.capabilities = limit(3100, 3200)

    async def scenario(session):
        await refusal_reason(session.controls.async_set_probe_target(0, 60))

    simulate(hub, scenario)
    assert hub.commands == []


@pytest.mark.parametrize("unclear_answer", [b"\x0d", limit(500, 500)])
@pytest.mark.parametrize("reported", [b"", limit(200, 700)])
def test_a_clear_answer_ends_an_unclear_probe_range(reported, unclear_answer):
    hub = SimulatedHub()
    hub.capabilities = reported
    ranges = []

    async def scenario(session):
        for answer in (None, unclear_answer, b""):
            if answer is not None:
                hub.push(0x88, answer)
                await asyncio.sleep(0.1)
            ranges.append(session.controls.limits(0))

    simulate(hub, scenario)
    first, unclear, clear = ranges
    assert first is not None
    assert unclear is None
    assert clear == first


def test_old_equal_duration_timer_cannot_confirm_a_new_start():
    hub = SimulatedHub()
    reasons = []

    async def scenario(session):
        original = hub.apply

        def other_timer(kind, payload):
            if kind == 0x02:
                hub.timers[payload[0]] = (ACTIVE, 10_000, 290_000)
            else:
                original(kind, payload)

        hub.apply = other_timer
        reasons.append(await refusal_reason(session.controls.async_start_timer(0, 5)))

    simulate(hub, scenario)
    assert reasons == ["not_confirmed"]


def test_probe_limit_selection_and_bounds():
    from types import SimpleNamespace

    from custom_components.weber_connect.capabilities import TemperatureLimits
    from custom_components.weber_connect.cook_controls import DEFAULT_LIMITS, CookControls

    controls = CookControls(SimpleNamespace(target_unreadable=lambda _slot: False))
    assert controls.limits(0) == DEFAULT_LIMITS
    controls.reported_limits = (TemperatureLimits(100, 900, 5), TemperatureLimits(200, 800, 1))
    assert controls.limits(0) == TemperatureLimits(100, 900)
    assert controls.limits(1) == TemperatureLimits(200, 800)
    controls.reported_limits = (TemperatureLimits(-100, 3100), TemperatureLimits(100, 900, 0))
    assert controls.limits(0) == TemperatureLimits(100, 900)
    assert controls.limits(1) == TemperatureLimits(0, 3000)
    controls.reported_limits = (TemperatureLimits(3100, 3200),)
    assert controls.limits(0) is None
    usable, unusable = TemperatureLimits(100, 900, 0), TemperatureLimits(0, 0, 1)
    for reported in ((usable, unusable), (unusable, usable)):
        controls.reported_limits = reported
        assert controls.limits(0) == controls.limits(2) == TemperatureLimits(100, 900)
        assert controls.limits(1) is None
    controls.reported_limits = (unusable,)
    assert controls.limits(0) == DEFAULT_LIMITS
    assert controls.limits(1) is None


def test_probe_write_gate_checks_each_command_and_current_state():
    from types import SimpleNamespace

    from custom_components.weber_connect.cook_commands import (
        RemoveProbeTarget,
        SendProbeTarget,
        StartProbeTarget,
    )
    from custom_components.weber_connect.cook_controls import SIMPLE_PROGRAM_HEX, CookControls

    unreadable = False
    controls = CookControls(SimpleNamespace(target_unreadable=lambda _slot: unreadable))
    send, start, remove = (
        SendProbeTarget(0, 1, 600),
        StartProbeTarget(0, 1, 600),
        RemoveProbeTarget(0, 1),
    )
    assert not controls._probe_command_allowed(send)
    probe = {"slot_index": 0, "state": "PROBED", "probe_temp_c": 25}
    controls._report = {"probes": [probe]}
    assert controls._probe_command_allowed(send)
    assert controls._probe_command_allowed(start)
    assert not controls._probe_command_allowed(remove)
    probe.update(state="ACTIVE", program_id_hex=SIMPLE_PROGRAM_HEX, plan_id=1)
    assert controls._probe_command_allowed(remove)
    assert not controls._probe_command_allowed(RemoveProbeTarget(0, 2))
    assert not controls._probe_command_allowed(send)
    # Only this plan, shown as stored by a report that is not late, can be started.
    probe["state"] = "READY"
    for valid in (False, True):
        controls._report_valid = valid
        assert controls._probe_command_allowed(start) is valid
        assert not controls._probe_command_allowed(send)
    assert not controls._probe_command_allowed(StartProbeTarget(0, 2, 600))
    probe.update(state="PROBED", probe_temp_c=60)
    assert not controls._probe_command_allowed(start)
    probe["probe_temp_c"] = None
    assert not controls._probe_command_allowed(send)
    probe["probe_temp_c"] = 25
    unreadable = True
    assert not controls._probe_command_allowed(start)
    unreadable = False
    controls.reported_limits = (TemperatureLimits(3100, 3200),)
    assert not controls._probe_command_allowed(send)


@pytest.mark.parametrize("stage", ["remove", "plan", "start"])
def test_reduced_access_is_checked_before_every_target_write(stage):
    from unittest.mock import patch

    from custom_components.weber_connect.cook_commands import (
        RemoveProbeTarget,
        SendProbeTarget,
        StartProbeTarget,
    )
    from custom_components.weber_connect.options import ControlAccess, WeberOptions

    hub = SimulatedHub()
    hub.probes[0].update(state=ACTIVE, plan=1, temperature=250)
    stop_at = {"remove": RemoveProbeTarget, "plan": SendProbeTarget, "start": StartProbeTarget}[
        stage
    ]

    async def scenario(session):
        controls = session.controls
        grant = WeberOptions(control_access=ControlAccess.CONTROLS)
        controls.options_provider = lambda: grant
        send = session.async_send_cook_command

        async def lower(command):
            nonlocal grant
            if isinstance(command, stop_at):
                grant = WeberOptions()
            await send(command)

        with patch.object(session, "async_send_cook_command", lower):
            reason = await refusal_reason(controls.async_set_probe_target(0, 60))
        assert reason == ("not_connected" if stage == "remove" else "target_not_replaced")
        grant = WeberOptions(control_access=ControlAccess.GRILL)
        assert not controls.permits(SendProbeTarget(0, 2, 600))

    simulate(hub, scenario)
    assert kinds(hub) == {"remove": [], "plan": [1], "start": [1, 4]}[stage]


@pytest.mark.parametrize("fault", ["limits", "guided", "reached", "missing"])
def test_probe_must_still_accept_target_after_storing_the_plan(fault):
    import asyncio
    from unittest.mock import patch

    from custom_components.weber_connect.cook_commands import SendProbeTarget

    hub = SimulatedHub()
    hub.probes[0].update(state=ACTIVE, plan=1, temperature=250)

    async def scenario(session):
        send = session.async_send_cook_command

        async def change_after_plan(command):
            await send(command)
            if isinstance(command, SendProbeTarget):
                if fault == "limits":
                    hub.push(0x88, limit(100, 500))
                elif fault == "guided":
                    hub.probes[0].update(state=ACTIVE, program=GUIDED, plan=5)
                else:
                    hub.probes[0]["temperature"] = None if fault == "missing" else 600
                hub.report()
                await asyncio.sleep(0.1)

        with patch.object(session, "async_send_cook_command", change_after_plan):
            assert (
                await refusal_reason(session.controls.async_set_probe_target(0, 60))
                == "target_not_replaced"
            )

    simulate(hub, scenario)
    assert kinds(hub) == [1, 4]


def test_timer_confirmation_counts_time_from_the_actual_write():
    import asyncio
    from unittest.mock import patch

    hub = SimulatedHub()

    async def scenario(session):
        send = session.async_send_cook_command

        async def delayed(command):
            await asyncio.sleep(8)
            await send(command)

        def earlier_timer(_kind, _payload):
            hub.timers[0] = (ACTIVE, 290_000, 10_000)
            hub.report()
            hub.timers.clear()

        with (
            patch.object(hub, "apply", earlier_timer),
            patch.object(session, "async_send_cook_command", delayed),
        ):
            assert await refusal_reason(session.controls.async_start_timer(0, 5)) == "not_confirmed"

    simulate(hub, scenario)
    assert kinds(hub) == [2]


def test_a_running_timer_report_replaces_the_idle_preflight_answer():
    from unittest.mock import patch

    hub = SimulatedHub()

    async def scenario(session):
        report = hub.report

        def both():
            report()
            hub.timers[0] = (ACTIVE, 290_000, 10_000)
            report()

        with patch.object(hub, "report", both):
            assert await refusal_reason(session.controls.async_start_timer(0, 5)) is not None

    simulate(hub, scenario)
    assert not hub.commands


@pytest.mark.parametrize("version", [9, 10, 11])
def test_unclocked_device_can_still_start_timers_and_set_targets(version):
    from unittest.mock import patch

    hub = SimulatedHub(version)
    push = hub.push

    def no_clock(kind, payload=b""):
        push(kind, payload[16:] if kind == 0x80 else payload)

    async def scenario(session):
        await session.controls.async_start_timer(0, 5)
        await session.controls.async_set_probe_target(0, 60)

    with patch.object(hub, "push", no_clock):
        simulate(hub, scenario)
    assert kinds(hub) == [2, 4, 1]
