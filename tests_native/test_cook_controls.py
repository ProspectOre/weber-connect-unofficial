"""Cook controls against a simulated Hub. No test contacts Weber or a device."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.components.number import NumberExtraStoredData
from homeassistant.core import State
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    mock_restore_cache_with_extra_data,
)

from custom_components.weber_connect import weber_cloud_socket as socket
from custom_components.weber_connect.const import (
    CONF_APPLIANCE_ID,
    CONF_CLOUD_PASSWORD,
    CONF_COMPANION_ID,
    CONF_MESSAGE_VERSION,
    CONF_MODEL_ID,
    DOMAIN,
)
from custom_components.weber_connect.cook_commands import ShutDown, StartTimer
from custom_components.weber_connect.cook_controls import CookControlError
from custom_components.weber_connect.products import SHUTDOWN_MODELS
from tests_native.test_cloud_recovery_e2e import _ScriptedCloudClient
from tests_native.test_cloud_socket import (
    APPLIANCE_ID,
    DEVICE_ID,
    FakeCloudClient,
    FakeHass,
    tlv,
)
from tests_native.test_cook_commands import limit
from tests_native.test_quiet_hub import _VirtualLoop

ZERO = bytes(16)
GUIDED = bytes(range(16))
IDLE, PROBED, ACTIVE, COMPLETE = 1, 2, 5, 7
READS = {0x05, 0x07, 0x0B, 0x0E}
BURNER = tlv(7, tlv(1, b"\x00") + tlv(2, b"\x08"))
CAN_SHUT_DOWN = tlv(21, (4).to_bytes(8, "little"))


class SimulatedHub:
    """A Hub that applies cook commands and reports its own state."""

    def __init__(self, version: int = 10) -> None:
        self.version = version
        self.wide = version >= 11
        self.frames: asyncio.Queue[bytes | Exception] = asyncio.Queue()
        self.commands: list[tuple[int, bytes]] = []
        self.reads: list[int] = []
        self.probes = {0: self.free_probe(), 1: self.free_probe(None)}
        self.timers: dict[int, tuple[int, int, int]] = {}
        self.plans: dict[int, tuple[bytes, bytes]] = {}
        self.capabilities = b""
        self.ignored: set[int] = set()
        self.refused: set[int] = set()
        self.power = b"\x01"
        self.cloud = b"\x03"
        self.settings = {6: b"\x00", 7: b"Hub"}
        self.burners = b""
        self.after_shutdown = b"\x02"
        self.silent = False
        self.uptime = 0

    @staticmethod
    def free_probe(temperature: int | None = 250) -> dict:
        return {"state": PROBED, "temperature": temperature, "program": ZERO, "plan": 0}

    def push(self, kind: int, payload: bytes = b"") -> None:
        self.frames.put_nowait(
            socket.encode_routed_message(
                APPLIANCE_ID, DEVICE_ID, 7, kind, payload, message_version=self.version
            )
        )

    def report(self) -> None:
        self.uptime += 1
        payload = tlv(9, b"\x01\0\0\0") + tlv(10, self.uptime.to_bytes(8, "little"))
        for slot, probe in self.probes.items():
            row = tlv(1, bytes([slot])) + tlv(2, b"\x01") + tlv(3, probe["program"])
            row += (
                tlv(16, probe["plan"].to_bytes(4, "little"))
                if self.wide
                else tlv(4, bytes([probe["plan"]]))
            )
            row += tlv(7, b"\x02") + tlv(12, bytes([probe["state"]]))
            if probe["temperature"] is not None:
                row += tlv(10, probe["temperature"].to_bytes(2, "little"))
            payload += tlv(4, row)
        for slot, (state, remaining, elapsed) in self.timers.items():
            row = tlv(1, bytes([slot])) + tlv(12, bytes([state]))
            row += tlv(5, remaining.to_bytes(4, "little")) + tlv(6, elapsed.to_bytes(4, "little"))
            payload += tlv(6, row)
        self.push(0x80, payload + self.burners)

    async def send(self, data: bytes) -> None:
        message = socket.decode_routed_message(data)
        kind, payload = message.type_value, message.payload
        if kind not in READS:
            self.commands.append((kind, payload))
        else:
            self.reads.append(kind)
        if self.silent or kind in self.ignored:
            return
        if kind in self.refused:
            self.push(0x87, b"\x01")
        elif kind == 0x05:
            self.report()
        elif kind == 0x07:
            settings = b"".join(tlv(tag, value) for tag, value in self.settings.items())
            self.push(0x83, tlv(4, self.cloud) + tlv(17, self.power) + settings)
        elif kind == 0x0E:
            self.push(0x88, self.capabilities)
        elif kind == 0x0B:
            plan = self.plans.get(payload[1])
            if plan is not None:
                self.push(0x86, payload + plan[0] + plan[1])
        else:
            self.apply(kind, payload)

    def apply(self, kind: int, payload: bytes) -> None:
        if kind == 0x09:
            assert len(payload) == 2 + payload[1]
            self.settings[payload[0]] = payload[2:]
        elif kind == 0x0C:
            assert payload == (b"\x01\x01\x00" if self.wide else b"\x00\x00\x80")
            self.power = self.after_shutdown
        elif kind == 0x02:
            slot, action, duration = payload[0], payload[1], int.from_bytes(payload[2:], "little")
            if action == 1:
                self.timers[slot] = (ACTIVE, duration - 400, 400)
            else:
                self.timers[slot] = (IDLE, 0, 0)
        elif kind == 0x04:
            size = 16 + (4 if self.wide else 1)
            index, session_type, slot = payload[size : size + 3]
            assert (index, session_type) == (0, 1)
            self.plans[slot] = (payload[:size], payload[size + 3 :])
        elif self.wide:
            action, slot = payload[2], payload[8]
            self.session(action, slot, payload[11:27], int.from_bytes(payload[29:], "little"))
        else:
            plan, action, _type, slot = payload[16:]
            self.session(action, slot, payload[:16], plan)

    def session(self, action: int, slot: int, program: bytes, plan: int) -> None:
        probe = self.probes[slot]
        if action == 4:
            assert (probe["program"], probe["plan"]) == (program, plan)
            probe["state"] = PROBED
        else:
            assert action == 2
            probe.update(state=ACTIVE, program=program, plan=plan)

    async def recv(self) -> bytes:
        item = await self.frames.get()
        if isinstance(item, Exception):
            raise item
        return item

    async def close(self) -> None:
        return None


def simulate(hub, scenario, *, errors=()):
    """Run a scenario against a live session on a virtual clock."""

    reported: list[str] = []

    async def main():
        loop = asyncio.get_running_loop()
        connect = AsyncMock(side_effect=[hub, *[TimeoutError("offline")] * 50])
        session = socket.WeberCloudSession(
            FakeHass(),
            FakeCloudClient(),
            APPLIANCE_ID,
            message_version=hub.version,
            subscribe_delay=0,
        )
        with (
            patch.object(socket, "connect", connect),
            patch.object(socket.ssl, "create_default_context", return_value=object()),
            patch.object(socket, "time", SimpleNamespace(monotonic=loop.time)),
        ):
            task = asyncio.create_task(session.async_run(lambda _status: None, reported.append))
            await asyncio.sleep(0.5)
            try:
                await scenario(session)
            finally:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

    with asyncio.Runner(loop_factory=_VirtualLoop) as runner:
        runner.run(main())
    assert reported == list(errors)


async def refused(change, reason, **placeholders):
    with pytest.raises(CookControlError) as error:
        await change
    assert (error.value.reason, error.value.placeholders) == (reason, placeholders)


def kinds(hub):
    return [kind for kind, _payload in hub.commands]


@pytest.mark.parametrize("version", [9, 10, 11])
def test_target_is_set_replaced_and_cleared_with_each_command_sent_once(version):
    hub = SimulatedHub(version)

    async def scenario(session):
        controls = session.controls
        await controls.async_set_probe_target(0, 62.8)
        assert kinds(hub) == [0x04, 0x01]
        assert hub.probes[0]["plan"] == 1
        await controls.async_set_probe_target(0, 71.1)
        assert kinds(hub) == [0x04, 0x01, 0x01, 0x04, 0x01]
        assert hub.probes[0]["plan"] == 2
        await controls.async_clear_probe_target(0)
        assert hub.probes[0]["state"] == PROBED
        await controls.async_clear_probe_target(0)
        assert len(hub.commands) == 6
        assert (controls.confirmed_changes, controls.unconfirmed_changes) == (4, 0)

    simulate(hub, scenario)


def test_a_finished_target_can_be_cleared_and_plan_ids_wrap():
    hub = SimulatedHub()
    hub.probes[0].update(state=COMPLETE, plan=255)

    async def scenario(session):
        await session.controls.async_set_probe_target(0, 60)
        assert hub.probes[0]["plan"] == 1

    simulate(hub, scenario)


def test_target_needs_a_usable_probe_and_temperature():
    hub = SimulatedHub()
    hub.capabilities = limit(100, 900, b"\x05") + limit(200, 800, b"\x01")

    async def scenario(session):
        controls = session.controls
        assert (controls.limits(0).minimum_dc, controls.limits(0).maximum_dc) == (100, 900)
        assert (controls.limits(1).minimum_dc, controls.limits(1).maximum_dc) == (200, 800)
        for value in (90.1, 9.9, float("nan"), float("inf")):
            await refused(
                controls.async_set_probe_target(0, value),
                "target_out_of_range",
                minimum="10",
                maximum="90",
            )
        await refused(controls.async_set_probe_target(1, 60), "probe_missing", number="2")
        await refused(controls.async_set_probe_target(9, 60), "probe_missing", number="10")
        session._probe_targets.requests_suspended = True
        await refused(controls.async_set_probe_target(0, 60), "target_unreadable")

    simulate(hub, scenario)
    assert hub.commands == []


@pytest.mark.parametrize(
    ("reported", "expected"),
    [
        (b"", (155, 1045)),
        (limit(-400, 5000), (0, 3000)),
        (limit(4000, 5000), (155, 1045)),
    ],
)
def test_reported_limits_never_exceed_the_fixed_ceiling(reported, expected):
    hub = SimulatedHub()
    hub.capabilities = reported

    async def scenario(session):
        limits = session.controls.limits(0)
        assert (limits.minimum_dc, limits.maximum_dc) == expected

    simulate(hub, scenario)


def test_a_guided_cook_is_never_changed():
    hub = SimulatedHub()
    hub.probes[0].update(state=ACTIVE, program=GUIDED, plan=3)

    async def scenario(session):
        for change in (
            session.controls.async_set_probe_target(0, 60),
            session.controls.async_clear_probe_target(0),
        ):
            await refused(change, "guided_cook", number="1")

    simulate(hub, scenario)
    assert hub.commands == []


@pytest.mark.parametrize("state", [0, 8, 99])
def test_an_unclear_slot_is_treated_as_in_use(state):
    hub = SimulatedHub()
    hub.probes[0]["state"] = state
    hub.timers[0] = (state, 0, 0)

    async def scenario(session):
        controls = session.controls
        for change in (
            controls.async_set_probe_target(0, 60),
            controls.async_clear_probe_target(0),
        ):
            await refused(change, "probe_state_unknown", number="1")
        await refused(controls.async_clear_probe_target(7), "probe_state_unknown", number="8")
        await refused(controls.async_start_timer(0, 5), "timer_state_unknown", number="1")

    simulate(hub, scenario)
    assert hub.commands == []


def test_a_probe_missing_from_the_report_does_not_confirm_a_removal():
    hub = SimulatedHub()
    hub.probes[0].update(state=ACTIVE, plan=1)

    async def scenario(session):
        with patch.object(hub, "session", lambda *_args: hub.probes.pop(0)):
            await refused(session.controls.async_clear_probe_target(0), "not_confirmed")

    simulate(hub, scenario)
    assert kinds(hub) == [0x01]


def test_timer_starts_once_and_cancels():
    hub = SimulatedHub()

    async def scenario(session):
        controls = session.controls
        await controls.async_cancel_timer(1)
        assert hub.commands == []
        await controls.async_start_timer(1, 5)
        assert hub.commands == [(0x02, bytes.fromhex("0101e0930400"))]
        await refused(controls.async_start_timer(1, 5), "timer_running", number="2")
        await controls.async_cancel_timer(1)
        await controls.async_start_timer(1, 1440)
        hub.timers[1] = (COMPLETE, 0, 86_400_000)
        hub.report()
        await asyncio.sleep(0.1)
        await controls.async_start_timer(1, 1)
        assert len(hub.commands) == 4

    simulate(hub, scenario)


def test_a_different_timer_is_not_mistaken_for_ours():
    hub = SimulatedHub()
    hub.ignored = {0x02}

    async def scenario(session):
        change = asyncio.create_task(session.controls.async_start_timer(0, 5))
        await asyncio.sleep(1)
        hub.timers[0] = (ACTIVE, 600_000, 0)
        await refused(change, "not_confirmed")

    simulate(hub, scenario)
    assert kinds(hub) == [0x02]


def test_an_ignored_command_is_unconfirmed_and_never_resent():
    hub = SimulatedHub()
    hub.ignored = {0x02}

    async def scenario(session):
        started = asyncio.get_running_loop().time()
        await refused(session.controls.async_start_timer(0, 5), "not_confirmed")
        assert asyncio.get_running_loop().time() - started == pytest.approx(15)
        assert session.controls.unconfirmed_changes == 1
        await asyncio.sleep(60)

    simulate(hub, scenario)
    assert kinds(hub) == [0x02]


def test_a_controller_error_ends_the_change_without_disturbing_readings():
    hub = SimulatedHub()
    hub.refused = {0x02}

    async def scenario(session):
        started = asyncio.get_running_loop().time()
        await refused(session.controls.async_start_timer(0, 5), "not_confirmed")
        assert asyncio.get_running_loop().time() - started < 1
        assert session.message_version == 10
        assert not session.program_reads_suspended
        assert session.cook_commands_ready
        hub.refused = set()
        await session.controls.async_start_timer(0, 5)

    # Reading failures would be reported here.
    simulate(hub, scenario)


def test_a_lost_replacement_says_the_old_target_is_gone():
    hub = SimulatedHub()

    async def scenario(session):
        await session.controls.async_set_probe_target(0, 60)
        hub.ignored = {0x04}
        hub.refused = set()
        with patch.object(hub, "session", wraps=hub.session) as applied:
            applied.side_effect = lambda action, *rest: (
                SimulatedHub.session(hub, action, *rest) if action == 4 else None
            )
            await refused(session.controls.async_set_probe_target(0, 70), "target_not_replaced")
        assert hub.probes[0]["state"] == PROBED

    simulate(hub, scenario)
    assert kinds(hub) == [0x04, 0x01, 0x01, 0x04, 0x01]


def test_nothing_more_is_sent_after_an_early_error():
    hub = SimulatedHub()
    hub.refused = {0x04}
    original = hub.send

    async def slow_send(data):
        await original(data)
        await asyncio.sleep(0.01)

    hub.send = slow_send

    async def scenario(session):
        await refused(session.controls.async_set_probe_target(0, 60), "not_confirmed")

    simulate(hub, scenario)
    assert kinds(hub) == [0x04]


def test_two_late_errors_for_one_change_never_count_as_failed_reads():
    hub = SimulatedHub(9)
    hub.refused = {0x04, 0x01}

    async def scenario(session):
        await refused(session.controls.async_set_probe_target(0, 60), "not_confirmed")
        await asyncio.sleep(1)
        assert kinds(hub) == [0x04, 0x01]
        assert session.message_version == 9
        assert not session.program_reads_suspended
        await asyncio.sleep(18)
        hub.push(0x87)
        await asyncio.sleep(1)

    # Reading failures would be reported here.
    simulate(hub, scenario)


def test_an_error_long_after_a_change_is_a_reading_failure_again():
    hub = SimulatedHub()

    async def scenario(session):
        await session.controls.async_start_timer(0, 5)
        await asyncio.sleep(21)
        hub.push(0x87)
        await asyncio.sleep(0.1)

    rejected = "The hub rejected the cloud request."
    simulate(
        hub,
        scenario,
        errors=[f"Weber Cloud connection failed (WeberCloudRequestRejected): {rejected}"],
    )


def test_a_guided_cook_started_since_the_last_report_is_seen_first():
    hub = SimulatedHub()

    async def scenario(session):
        await asyncio.sleep(5)
        hub.probes[0].update(state=ACTIVE, program=GUIDED, plan=3)
        await refused(session.controls.async_set_probe_target(0, 60), "guided_cook", number="1")

    simulate(hub, scenario)
    assert hub.commands == []


@pytest.mark.parametrize("closed", [False, True])
def test_nothing_is_sent_when_the_hub_does_not_say_what_it_is_doing(closed):
    hub = SimulatedHub()

    async def scenario(session):
        hub.ignored = {0x05}
        change = asyncio.create_task(session.controls.async_start_timer(0, 5))
        await asyncio.sleep(0.1)
        if closed:
            hub.frames.put_nowait(ConnectionResetError())
        await refused(change, "not_connected")
        await asyncio.sleep(0.5)

    offline = "Weber Cloud connection failed (TimeoutError): offline"
    simulate(hub, scenario, errors=[offline] if closed else [])
    assert hub.commands == []


@pytest.mark.parametrize("change", ["power", "cloud", "silent"])
def test_nothing_is_sent_to_a_hub_that_is_off_away_or_silent(change):
    hub = SimulatedHub()

    async def scenario(session):
        if change == "power":
            hub.power = b"\x03"
        elif change == "cloud":
            hub.cloud = b"\x01"
        else:
            hub.silent = True
        if change == "silent":
            await asyncio.sleep(31)
        else:
            await session._async_send_status_read()
            await asyncio.sleep(0.1)
        await refused(session.controls.async_start_timer(0, 5), "not_connected")

    errors = (
        ["Weber Cloud connection failed (TimeoutError): No response before the connection deadline"]
        if change == "silent"
        else []
    )
    simulate(hub, scenario, errors=errors)
    assert hub.commands == []


def test_a_closed_socket_ends_the_change_and_is_never_reopened_for_it():
    hub = SimulatedHub()
    hub.ignored = {0x02}

    async def scenario(session):
        change = asyncio.create_task(session.controls.async_start_timer(0, 5))
        await asyncio.sleep(0.1)
        hub.frames.put_nowait(ConnectionResetError())
        await refused(change, "not_confirmed")
        await refused(session.controls.async_start_timer(0, 5), "not_connected")
        with pytest.raises(socket.WeberCloudSocketError):
            await session.async_send_cook_command(StartTimer(0, 5))
        with pytest.raises(socket.WeberCloudSocketError):
            await session.async_request_cook_report()
        await asyncio.sleep(0.5)

    simulate(
        hub,
        scenario,
        errors=["Weber Cloud connection failed (TimeoutError): offline"],
    )
    assert kinds(hub) == [0x02]


def test_changes_run_one_at_a_time():
    hub = SimulatedHub()

    async def scenario(session):
        controls = session.controls
        results = await asyncio.gather(
            controls.async_start_timer(0, 5),
            controls.async_start_timer(0, 10),
            controls.async_set_probe_target(0, 60),
            return_exceptions=True,
        )
        assert results[0] is None and results[2] is None
        assert isinstance(results[1], CookControlError)

    simulate(hub, scenario)
    assert kinds(hub) == [0x02, 0x04, 0x01]


def test_settings_are_sent_once_and_confirmed_by_the_hub():
    hub = SimulatedHub()

    async def scenario(session):
        controls = session.controls
        await controls.async_set_temperature_unit("celsius")
        await controls.async_set_display_name("Hub")
        assert hub.commands == []
        await controls.async_set_temperature_unit("fahrenheit")
        await controls.async_set_display_name("Patio")
        assert hub.settings == {6: b"\x01", 7: b"Patio"}
        await controls.async_set_temperature_unit("celsius")
        for name in (" ", "a\nb", "é" * 125):
            await refused(controls.async_set_display_name(name), "name_invalid")

    simulate(hub, scenario)
    assert kinds(hub) == [0x09] * 3


def test_a_setting_the_hub_ignores_or_shortens_is_unconfirmed():
    hub = SimulatedHub()

    async def scenario(session):
        hub.ignored = {0x09}
        await refused(session.controls.async_set_temperature_unit("fahrenheit"), "not_confirmed")
        hub.ignored = set()
        with patch.object(hub, "apply", lambda *_args: hub.settings.update({7: b"Pat"})):
            await refused(session.controls.async_set_display_name("Patio"), "not_confirmed")

    simulate(hub, scenario)
    assert kinds(hub) == [0x09] * 2


def test_a_setting_the_hub_does_not_report_is_never_changed():
    hub = SimulatedHub()
    hub.settings = {}

    async def scenario(session):
        await refused(
            session.controls.async_set_temperature_unit("fahrenheit"), "setting_unreadable"
        )

    simulate(hub, scenario)
    assert hub.commands == []


def test_a_closed_socket_refuses_a_settings_read():
    hub = SimulatedHub()

    async def scenario(session):
        hub.frames.put_nowait(ConnectionResetError())
        await asyncio.sleep(0.1)
        with pytest.raises(socket.WeberCloudSocketError):
            await session.async_request_settings_report()
        await asyncio.sleep(0.5)

    simulate(hub, scenario, errors=["Weber Cloud connection failed (TimeoutError): offline"])


@pytest.mark.parametrize("reconnected", [False, True])
def test_burners_seen_once_block_every_later_change(reconnected):
    hub = SimulatedHub()

    async def scenario(session):
        hub.burners = BURNER
        hub.report()
        await asyncio.sleep(0.1)
        hub.burners = b""
        if reconnected:
            session.controls.connection_closed()
        hub.report()
        await asyncio.sleep(0.1)
        await refused(session.controls.async_start_timer(0, 5), "model_not_supported")

    simulate(hub, scenario)
    assert hub.commands == []


def test_burners_first_seen_in_the_fresh_report_block_the_change():
    hub = SimulatedHub()

    async def scenario(session):
        hub.burners = BURNER
        await refused(session.controls.async_start_timer(0, 5), "model_not_supported")

    simulate(hub, scenario)
    assert hub.commands == []


def test_a_grill_that_shares_the_hub_model_id_is_never_changed():
    hub = SimulatedHub()
    hub.burners = BURNER

    async def scenario(session):
        await refused(session.controls.async_start_timer(0, 5), "model_not_supported")
        await refused(session.controls.async_set_display_name("Patio"), "model_not_supported")

    simulate(hub, scenario)
    assert hub.commands == []


def simulated_grill(version=10):
    """A made-up grill. No real one is cleared for shutdown."""

    hub = SimulatedHub(version)
    hub.burners = BURNER
    hub.capabilities = CAN_SHUT_DOWN
    hub.power = b"\x01"
    return hub


def clear(session):
    session.shutdown_cleared = True
    session.controls.burners_expected = True
    return session.controls


@pytest.mark.parametrize("version", [9, 10, 11])
@pytest.mark.parametrize("stopped", [b"\x00", b"\x02", b"\x03"])
def test_a_prepared_shutdown_is_sent_once_and_confirmed(version, stopped):
    hub = simulated_grill(version)
    hub.after_shutdown = stopped

    async def scenario(session):
        controls = clear(session)
        controls.prepare_shutdown()
        await controls.async_shut_down()
        assert controls.confirmed_changes == 1
        await refused(controls.async_shut_down(), "shutdown_not_prepared")

    simulate(hub, scenario)
    assert kinds(hub) == [0x0C]


def test_shutdown_needs_a_recent_preparation_each_time():
    hub = simulated_grill()

    async def scenario(session):
        controls = clear(session)
        await refused(controls.async_shut_down(), "shutdown_not_prepared")
        controls.prepare_shutdown()
        await asyncio.sleep(60)
        await refused(controls.async_shut_down(), "shutdown_not_prepared")

    simulate(hub, scenario)
    assert hub.commands == []


@pytest.mark.parametrize("state", [b"\x00", b"\x02", b"\x09"])
def test_shutdown_is_sent_only_to_a_grill_that_is_cooking(state):
    hub = simulated_grill()
    hub.power = state

    async def scenario(session):
        controls = clear(session)
        controls.prepare_shutdown()
        await refused(controls.async_shut_down(), "shutdown_not_cooking")

    simulate(hub, scenario)
    assert hub.commands == []


def test_shutdown_is_not_sent_when_the_grill_does_not_answer():
    hub = simulated_grill()

    async def scenario(session):
        controls = clear(session)
        hub.ignored = {0x07}
        controls.prepare_shutdown()
        await refused(controls.async_shut_down(), "shutdown_not_sent")

    simulate(hub, scenario)
    assert hub.commands == []


@pytest.mark.parametrize("answer", ["ignored", "refused"])
def test_an_unconfirmed_shutdown_says_so_and_is_never_resent(answer):
    hub = simulated_grill()
    setattr(hub, answer, {0x0C})

    async def scenario(session):
        controls = clear(session)
        controls.prepare_shutdown()
        await refused(controls.async_shut_down(), "shutdown_not_confirmed")
        await asyncio.sleep(60)

    simulate(hub, scenario)
    assert kinds(hub) == [0x0C]


@pytest.mark.parametrize("cleared", [False, True])
def test_shutdown_is_refused_for_an_uncleared_or_unable_grill(cleared):
    hub = simulated_grill()
    if cleared:
        hub.capabilities = b""

    async def scenario(session):
        controls = clear(session)
        session.shutdown_cleared = cleared
        controls.prepare_shutdown()
        await refused(controls.async_shut_down(), "shutdown_not_supported")
        if not cleared:
            with pytest.raises(socket.WeberCloudSocketError, match="not cleared"):
                await session.async_send_cook_command(ShutDown())

    simulate(hub, scenario)
    assert hub.commands == []


@pytest.mark.parametrize("cleared", [False, True])
@pytest.mark.usefixtures("enable_custom_integrations")
async def test_no_product_shows_shutdown_until_its_code_clears_it(hass, cleared):
    assert frozenset() == SHUTDOWN_MODELS
    address = "AA:BB:CC:DD:EE:FF"
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Genesis",
        unique_id=address,
        data={
            "address": address,
            CONF_COMPANION_ID: DEVICE_ID,
            CONF_CLOUD_PASSWORD: "test-password",
            CONF_APPLIANCE_ID: APPLIANCE_ID,
            CONF_MESSAGE_VERSION: 10,
            CONF_MODEL_ID: 8,
        },
    )
    entry.add_to_hass(hass)
    hub = simulated_grill()
    models = frozenset({"Genesis Smart Grill"} if cleared else ())
    with (
        patch("custom_components.weber_connect.products.SHUTDOWN_MODELS", models),
        patch("custom_components.weber_connect.coordinator.WeberCloudClient", _ScriptedCloudClient),
        patch.object(socket, "connect", AsyncMock(return_value=hub)),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        registry = er.async_get(hass)
        prepare, confirm = (
            registry.async_get_entity_id("button", DOMAIN, f"{address}_{key}")
            for key in ("prepare_shutdown", "confirm_shutdown")
        )
        assert (prepare is not None, confirm is not None) == (cleared, cleared)
        assert entry.runtime_data.coordinator.cloud_session.shutdown_cleared is cleared
        if cleared:
            async with asyncio.timeout(5):
                while not entry.runtime_data.coordinator.data["connected"]:
                    await asyncio.sleep(0.02)
            await hass.async_block_till_done()

            async def press(entity_id):
                await hass.services.async_call(
                    "button", "press", {"entity_id": entity_id}, blocking=True
                )

            with pytest.raises(HomeAssistantError, match="Press Prepare to shut down first"):
                await press(confirm)
            await press(prepare)
            assert hub.commands == []
            await press(confirm)
            assert kinds(hub) == [0x0C]
        assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize(
    ("model_id", "title", "expected"),
    [
        (1, "Connect Smart Grilling Hub", True),
        (1, "Patio", True),
        (None, "Connect Smart Grilling Hub", False),
        (1, "Searwood 600", False),
        (1, "SmokeFire EX4", False),
        (2, "SmokeFire", False),
        (8, "Genesis", False),
        (99, "Something new", False),
    ],
)
@pytest.mark.usefixtures("enable_custom_integrations")
async def test_only_a_connect_hub_gets_controls(hass, model_id, title, expected):
    address = "AA:BB:CC:DD:EE:FF"
    data = {
        "address": address,
        CONF_COMPANION_ID: DEVICE_ID,
        CONF_CLOUD_PASSWORD: "test-password",
        CONF_APPLIANCE_ID: APPLIANCE_ID,
        CONF_MESSAGE_VERSION: 10,
    }
    if model_id is not None:
        data[CONF_MODEL_ID] = model_id
    entry = MockConfigEntry(domain=DOMAIN, title=title, unique_id=address, data=data)
    entry.add_to_hass(hass)
    with (
        patch("custom_components.weber_connect.coordinator.WeberCloudClient", _ScriptedCloudClient),
        patch.object(socket, "connect", AsyncMock(return_value=SimulatedHub())),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        registry = er.async_get(hass)
        domains = {
            item.domain for item in er.async_entries_for_config_entry(registry, entry.entry_id)
        }
        controls = {"button", "number", "select", "text"}
        assert domains & controls == (controls if expected else set())
        assert "sensor" in domains
        assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_home_assistant_entities_control_the_simulated_hub(hass):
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
            CONF_MODEL_ID: 1,
        },
    )
    entry.add_to_hass(hass)
    hub = SimulatedHub()
    hub.probes[2] = hub.free_probe()
    registry = er.async_get(hass)
    minutes = registry.async_get_or_create(
        "number", DOMAIN, f"{address}_timer_1_duration", config_entry=entry
    ).entity_id
    stored = NumberExtraStoredData(1440, 1, 1, "min", 12)
    mock_restore_cache_with_extra_data(hass, [(State(minutes, "12"), stored.as_dict())])

    def entity_id(domain, key):
        return registry.async_get_entity_id(domain, DOMAIN, f"{address}_{key}")

    async def call(domain, service, key, **data):
        await hass.services.async_call(
            domain, service, {"entity_id": entity_id(domain, key), **data}, blocking=True
        )
        await asyncio.sleep(0.05)

    with (
        patch("custom_components.weber_connect.coordinator.WeberCloudClient", _ScriptedCloudClient),
        patch.object(socket, "connect", AsyncMock(return_value=hub)),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        async with asyncio.timeout(5):
            while entity_id("number", "probe_3_set_target") is None:
                await asyncio.sleep(0.02)
        await hass.async_block_till_done()

        target = entity_id("number", "probe_1_set_target")
        assert hass.states.get(target).state == "unknown"
        assert hass.states.get(target).attributes["max"] == 104.5
        await call("number", "set_value", "probe_1_set_target", value=62.8)
        assert hass.states.get(target).state == "62.8"
        with pytest.raises(ServiceValidationError):
            await call("number", "set_value", "probe_1_set_target", value=200)
        await call("button", "press", "probe_1_clear_target")
        assert hass.states.get(target).state == "unknown"

        assert hass.states.get(minutes).state == "12"
        await call("button", "press", "timer_1_start")
        assert hub.commands[-1] == (0x02, bytes.fromhex("000180fc0a00"))
        with pytest.raises(HomeAssistantError, match="Timer 1 is already running"):
            await call("button", "press", "timer_1_start")
        await call("button", "press", "timer_1_cancel")
        await call("number", "set_value", "timer_1_duration", value=7)
        assert hass.states.get(minutes).state == "7"

        assert registry.async_get(entity_id("button", "timer_2_start")).disabled
        unit, name = entity_id("select", "temperature_unit"), entity_id("text", "hub_name")
        assert (hass.states.get(unit).state, hass.states.get(name).state) == ("celsius", "Hub")
        await call("select", "select_option", "temperature_unit", option="fahrenheit")
        await call("text", "set_value", "hub_name", value=" Patio ")
        assert hub.commands[-2:] == [(0x09, b"\x06\x01\x01"), (0x09, b"\x07\x05Patio")]
        assert (hass.states.get(unit).state, hass.states.get(name).state) == ("fahrenheit", "Patio")
        hub.settings[7] = b"N" * 255
        await call("select", "select_option", "temperature_unit", option="celsius")
        assert hass.states.get(name).state == "N" * 255
        assert entry.title == "Connect Smart Grilling Hub"
        entry.runtime_data.coordinator._async_expire_readings()
        await hass.async_block_till_done()
        assert hass.states.get(target).state == "unavailable"
        assert hass.states.get(minutes).state == "7"
        assert await hass.config_entries.async_unload(entry.entry_id)
