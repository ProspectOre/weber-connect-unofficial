"""Cook controls against a simulated Hub. No test contacts Weber or a device."""

from __future__ import annotations

import asyncio
import math
from contextlib import contextmanager, suppress
from dataclasses import replace
from datetime import timedelta
from functools import partial
from itertools import pairwise
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.components.number import NumberExtraStoredData
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import State, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import restore_state
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util import dt as dt_util

from custom_components.weber_connect import weber_cloud_socket as socket
from custom_components.weber_connect.const import (
    CONF_APPLIANCE_ID,
    CONF_CLOUD_PASSWORD,
    CONF_COMPANION_ID,
    CONF_MESSAGE_VERSION,
    CONF_MODEL_ID,
    CONTROL_PLATFORMS,
    DOMAIN,
)
from custom_components.weber_connect.cook_commands import (
    BurnerSetting,
    RemoveProbeTarget,
    SetBurners,
    SetDisplayContent,
    SetGrillTemperature,
    ShutDown,
    StartTimer,
    ToggleLight,
)
from custom_components.weber_connect.cook_controls import CommandNotSentError, CookControlError
from custom_components.weber_connect.options import ControlAccess, WeberOptions
from custom_components.weber_connect.timer_lengths import TimerLengths
from tests_native.ha_testing import (
    MockConfigEntry,
    mock_restore_cache_with_extra_data,
)
from tests_native.test_cloud_recovery_e2e import _ScriptedCloudClient
from tests_native.test_cloud_socket import (
    APPLIANCE_ID,
    DEVICE_ID,
    FakeCloudClient,
    FakeHass,
    tlv,
)
from tests_native.test_cook_commands import limit
from tests_native.test_probe_targets import PROGRAM_ID, program_frame
from tests_native.test_quiet_hub import _VirtualLoop

ZERO = bytes(16)
GUIDED = bytes(range(16))
IDLE, PROBED, READY, ACTIVE, COMPLETE, ACTIVE_FIXED = 1, 2, 4, 5, 7, 9
READS = {0x05, 0x07, 0x0B, 0x0E}
GRILL_MODE, MANUAL_MODE = 1, 7
MAIN, SEAR, BROILER = 10, 12, 14
SILENCE_ERROR = (
    "Weber Cloud connection failed (TimeoutError): No response before the connection deadline"
)


def capabilities(
    *,
    interfaces=0b110,
    bits=1 << 2 | 1 << 15,
    grill_limits=((900, 3000),),
    burners=((0, MAIN), (1, SEAR), (2, MAIN)),
    without_levels=(),
):
    """What a made-up grill says it can do."""

    return (
        tlv(2, bytes([len(burners)]))
        + tlv(8, interfaces.to_bytes(8, "little"))
        + b"".join(
            tlv(
                17,
                tlv(1, bytes([index]))
                + tlv(2, bytes([kind]))
                + tlv(3, b"\x00" if index in without_levels else b"\x0a"),
            )
            for index, kind in burners
        )
        + tlv(21, bits.to_bytes(8, "little"))
        + b"".join(limit(low, high, tag=14) for low, high in grill_limits)
    )


def burner(index, *, kind=MAIN, state=2, intensity=113, flame=1, locked=0):
    """One reported burner. An intensity of 113 is level 5."""

    values = (index, kind, state, intensity, intensity, flame, locked)
    return {tag: value for tag, value in enumerate(values, 1) if value is not None}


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
        self.store_delay = 0.0
        self.reports_stored_plan = True
        self.capabilities = b""
        self.ignored: set[int] = set()
        self.refused: set[int] = set()
        self.power = b"\x01"
        self.cloud = b"\x03"
        self.settings = {6: b"\x00", 7: b"Hub"}
        self.burners: list[dict[int, int]] = []
        self.mode: int | None = None
        self.grill_target: int | None = None
        self.after_shutdown = b"\x02"
        self.silent = False
        # A real Hub was seen sending its own reports while nothing sent to it arrived.
        self.deaf = False
        self.uptime = 0
        self.boot = 1

    @staticmethod
    def free_probe(temperature: int | None = 250) -> dict:
        return {"state": PROBED, "temperature": temperature, "program": ZERO, "plan": 0}

    def push(self, kind: int, payload: bytes = b"", *, sequence: int = 7) -> None:
        self.frames.put_nowait(
            socket.encode_routed_message(
                APPLIANCE_ID, DEVICE_ID, sequence, kind, payload, message_version=self.version
            )
        )

    def report(self) -> None:
        self.uptime += 1
        payload = tlv(9, self.boot.to_bytes(4, "little")) + tlv(
            10, self.uptime.to_bytes(8, "little")
        )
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
            payload += tlv(4, row + probe.get("extra", b""))
        for slot, (state, remaining, elapsed) in self.timers.items():
            row = tlv(1, bytes([slot])) + tlv(12, bytes([state]))
            row += tlv(5, remaining.to_bytes(4, "little")) + tlv(6, elapsed.to_bytes(4, "little"))
            payload += tlv(6, row)
        for row in self.burners:
            payload += tlv(7, b"".join(tlv(tag, bytes([value])) for tag, value in row.items()))
        if self.mode is not None:
            payload += tlv(3, bytes([self.mode]))
        if self.grill_target is not None:
            payload += tlv(1, self.grill_target.to_bytes(2, "little"))
        self.push(0x80, payload)

    async def send(self, data: bytes) -> None:
        self.process(data)

    def process(self, data: bytes) -> None:
        message = socket.decode_routed_message(data)
        kind, payload = message.type_value, message.payload
        if kind not in READS:
            self.commands.append((kind, payload))
        else:
            self.reads.append(kind)
        if self.silent or self.deaf or kind in self.ignored:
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
            self.set_mode(payload)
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
            store = partial(self.store, slot, payload[:size], payload[size + 3 :])
            if self.store_delay:
                asyncio.get_running_loop().call_later(self.store_delay, store)
            else:
                store()
        elif self.wide:
            action, slot = payload[2], payload[8]
            self.session(action, slot, payload[11:27], int.from_bytes(payload[29:], "little"))
        else:
            plan, action, _type, slot = payload[16:]
            self.session(action, slot, payload[:16], plan)

    def store(self, slot: int, plan: bytes, steps: bytes) -> None:
        self.plans[slot] = (plan, steps)
        if self.reports_stored_plan:
            self.probes[slot].update(
                state=READY, program=plan[:16], plan=int.from_bytes(plan[16:], "little")
            )

    def set_mode(self, payload: bytes) -> None:
        if payload == (b"\x01\x01\x00" if self.wide else b"\x00\x00\x80"):
            self.power = self.after_shutdown
        elif payload[2 if self.wide else 0] == GRILL_MODE:
            assert payload[:-2] == (b"\x01\x01\x01\x02\x02" if self.wide else b"\x01")
            self.grill_target = int.from_bytes(payload[-2:], "little")
        else:
            # Every burner, and nothing else, follows the mode.
            assert payload[:3] == b"\x01\x01\x07"
            rows = [payload[at : at + 14] for at in range(3, len(payload), 14)]
            for row in rows:
                assert (row[0], row[1], row[2::3]) == (4, 12, b"\x01\x02\x03\x04")
                flame = int(row[7] == 2)
                self.burners[row[4]].update(
                    {3: row[7], 4: row[10], 5: row[10], 6: flame, 7: row[13]}
                )

    def session(self, action: int, slot: int, program: bytes, plan: int) -> None:
        probe = self.probes[slot]
        if action == 4:
            assert (probe["program"], probe["plan"]) == (program, plan)
            probe["state"] = PROBED
        else:
            assert action == 2
            stored = program + plan.to_bytes(4 if self.wide else 1, "little")
            # A real Hub says nothing about a start that arrives before its plan.
            if self.plans.get(slot, (None,))[0] == stored:
                probe.update(state=ACTIVE, program=program, plan=plan)

    def go_deaf(self) -> None:
        """Take no more requests, but keep sending reports unasked."""

        self.deaf = True
        self.report_unasked()

    def report_unasked(self) -> None:
        if self.deaf:
            self.report()
            settings = b"".join(tlv(tag, value) for tag, value in self.settings.items())
            self.push(0x83, tlv(4, self.cloud) + tlv(17, self.power) + settings)
            asyncio.get_running_loop().call_later(10, self.report_unasked)

    async def recv(self) -> bytes:
        item = await self.frames.get()
        if isinstance(item, Exception):
            raise item
        return item

    async def close(self) -> None:
        return None


def simulate(
    hub, scenario, *, errors=(), access=ControlAccess.CONTROLS, override=False, known=False
):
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
            known_to_answer=known,
        )
        session.controls.access = access
        session.controls.burner_override = override
        with (
            patch.object(socket, "connect", connect),
            patch.object(socket.ssl, "create_default_context", return_value=object()),
            patch.object(socket, "time", SimpleNamespace(monotonic=loop.time)),
        ):
            task = asyncio.create_task(session.async_run(lambda _status: None, reported.append))
            await asyncio.sleep(1)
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


def test_a_target_is_confirmed_as_soon_as_it_is_read_back():
    hub = SimulatedHub()
    push = hub.push

    def push_no_report_after_the_target(kind, payload=b""):
        push(kind, payload)
        if kind == 0x86:
            hub.ignored = {0x05}

    hub.push = push_no_report_after_the_target

    async def scenario(session):
        started = asyncio.get_running_loop().time()
        await session.controls.async_set_probe_target(0, 60)
        assert asyncio.get_running_loop().time() - started < 10
        assert session._probe_targets.read_counts["matched"] == 1

    simulate(hub, scenario)


def test_a_target_that_reads_back_differently_is_not_confirmed():
    hub = SimulatedHub()
    store = hub.store

    def store_another_temperature(slot, plan, steps):
        other = steps.replace((600).to_bytes(2, "little"), (700).to_bytes(2, "little"))
        assert other != steps
        store(slot, plan, other)

    hub.store = store_another_temperature

    async def scenario(session):
        await refused(session.controls.async_set_probe_target(0, 60), "not_confirmed")
        assert session._probe_targets.read_counts["matched"] == 1

    simulate(hub, scenario)


def test_a_connection_lost_while_asking_sends_nothing():
    hub = SimulatedHub()

    async def scenario(session):
        lost = socket.WeberCloudSocketError("lost")
        with patch.object(session, "async_takes_requests", side_effect=lost):
            await refused(session.controls.async_start_timer(0, 5), "not_connected")
        assert hub.commands == []

    simulate(hub, scenario)


HARMLESS_CHANGES = {
    "target": lambda controls: controls.async_set_probe_target(0, 60),
    "new target": lambda controls: controls.async_set_probe_target(1, 60),
    "clear target": lambda controls: controls.async_clear_probe_target(1),
    "timer": lambda controls: controls.async_start_timer(0, 5),
    "cancel timer": lambda controls: controls.async_cancel_timer(1),
    "name": lambda controls: controls.async_set_display_name("Patio"),
    "light": lambda controls: controls.async_toggle_light(),
}


@pytest.mark.parametrize("change", HARMLESS_CHANGES.values(), ids=HARMLESS_CHANGES)
def test_nothing_is_sent_to_a_hub_that_reports_but_takes_no_requests(change):
    hub = simulated_grill()
    hub.probes[1].update(temperature=250, state=ACTIVE, plan=3)
    hub.timers[1] = (ACTIVE, 300, 0)

    async def scenario(session):
        hub.go_deaf()
        started = asyncio.get_running_loop().time()
        await refused(change(session.controls), "not_taking_requests")
        assert asyncio.get_running_loop().time() - started <= 25
        assert hub.commands == []
        assert hub.probes[1]["state"] == ACTIVE
        hub.deaf = False
        await change(session.controls)
        assert hub.commands

    simulate(hub, scenario, known=True, access=ControlAccess.GRILL)


def test_a_hub_that_was_already_deaf_at_a_restart_is_recognized():
    hub = SimulatedHub()

    async def scenario(session):
        assert not session.capabilities_received
        await refused(session.controls.async_start_timer(0, 5), "not_taking_requests")
        assert hub.commands == []

    async def start(session):
        hub.report_unasked()
        await asyncio.sleep(1)
        await scenario(session)

    hub.deaf = True
    simulate(hub, start, known=True)


def test_a_device_that_never_answers_the_question_keeps_its_controls():
    hub = SimulatedHub()
    hub.ignored = {0x0E}

    async def scenario(session):
        await session.controls.async_start_timer(0, 5)
        await session.controls.async_set_probe_target(0, 60)
        assert kinds(hub) == [0x02, 0x04, 0x01]

    simulate(hub, scenario)


@pytest.mark.parametrize("cause", ["update", "never recovers"])
def test_a_device_that_stops_answering_for_good_gets_its_controls_back(cause):
    hub = SimulatedHub()
    remembered = []

    async def scenario(session):
        session.answer_callback = remembered.append
        if cause == "update":
            hub.ignored = {0x0E}
            hub.boot += 1
            hub.uptime = 0
        else:
            hub.go_deaf()
        await asyncio.sleep(30)
        await refused(session.controls.async_start_timer(0, 5), "not_taking_requests")
        await asyncio.sleep(1800)
        await refused(session.controls.async_start_timer(0, 5), "not_taking_requests")
        assert remembered == []
        await asyncio.sleep(2000)
        assert remembered == [False]
        assert hub.commands == []
        if cause == "update":
            await session.controls.async_start_timer(0, 5)
        else:
            await refused(session.controls.async_start_timer(0, 5), "not_confirmed")
        # Asking went on, so the next answer restores the check.
        hub.ignored = set()
        hub.deaf = False
        await asyncio.sleep(400)
        assert remembered == [False, True]

    simulate(hub, scenario, known=True)


def test_an_answer_to_the_app_does_not_show_that_requests_arrive():
    # A real Hub's answers to the Weber app reached Home Assistant too.
    hub = SimulatedHub()

    async def scenario(session):
        hub.go_deaf()
        await asyncio.sleep(1)
        hub.push(0x88, hub.capabilities)
        await asyncio.sleep(1)
        await refused(session.controls.async_start_timer(0, 5), "not_taking_requests")
        assert hub.commands == []

    simulate(hub, scenario, known=True)


def test_a_device_that_answers_only_the_app_keeps_its_controls():
    hub = SimulatedHub()
    hub.ignored = {0x0E}
    remembered = []

    async def scenario(session):
        session.answer_callback = remembered.append
        await asyncio.sleep(16)
        while hub.reads.count(0x0E) < 6:
            await asyncio.sleep(16)
            if asyncio.get_running_loop().time() - session._unanswered[0x0E] > 15:
                hub.push(0x88, hub.capabilities)
        assert session.capabilities_received
        assert remembered == []
        await session.controls.async_start_timer(0, 5)
        assert kinds(hub) == [0x02]

    simulate(hub, scenario)


@pytest.mark.parametrize("known", [False, True])
def test_one_answer_to_the_app_at_the_wrong_moment_proves_nothing(known):
    hub = SimulatedHub()
    hub.ignored = {0x0E}
    remembered = []

    async def scenario(session):
        session.answer_callback = remembered.append
        send = hub.send

        async def send_while_the_app_asks(data):
            await send(data)
            # Every third question of ours meets an answer that is meant for the app.
            if (
                socket.decode_routed_message(data).type_value == 0x0E
                and hub.reads.count(0x0E) % 3 == 0
            ):
                hub.push(0x88, hub.capabilities)

        hub.send = send_while_the_app_asks
        await asyncio.sleep(24 * 3600)
        assert remembered == ([False] if known else [])

    simulate(hub, scenario, known=known)


@pytest.mark.parametrize("cause", ["restart", "reconnect"])
def test_a_question_lost_to_a_restart_or_reconnect_counts_as_unanswered(cause):
    hub = SimulatedHub()
    hub.ignored = {0x0E}
    remembered = []

    async def scenario(session):
        session.answer_callback = remembered.append

        async def next_question():
            asked = hub.reads.count(0x0E)
            while hub.reads.count(0x0E) == asked:
                await asyncio.sleep(1)

        await next_question()
        hub.push(0x88, hub.capabilities)
        await next_question()
        if cause == "restart":
            hub.boot += 1
            hub.uptime = 0
            await asyncio.sleep(15)
            await next_question()
        else:
            with patch.object(socket, "connect", AsyncMock(return_value=hub)):
                hub.frames.put_nowait(ConnectionError("closed"))
                await next_question()
        hub.push(0x88, hub.capabilities)
        await asyncio.sleep(1)
        assert 0x0E not in session._unanswered
        assert remembered == []

    simulate(hub, scenario)


def test_a_closed_connection_is_not_asked():
    async def scenario():
        session = socket.WeberCloudSession(
            FakeHass(), FakeCloudClient(), APPLIANCE_ID, known_to_answer=True
        )
        with pytest.raises(socket.WeberCloudSocketError):
            await session.async_takes_requests()

    asyncio.run(scenario())


def test_a_device_that_answers_is_known_after_two_questions():
    hub = SimulatedHub()
    remembered = []

    async def scenario(session):
        session.answer_callback = remembered.append
        assert not session._known_to_answer
        await asyncio.sleep(35)
        assert remembered == [True]
        asked = hub.reads.count(0x0E)
        await asyncio.sleep(3600)
        assert hub.reads.count(0x0E) == asked

    simulate(hub, scenario)


def test_answers_to_the_app_do_not_keep_a_device_refused():
    hub = SimulatedHub()
    remembered = []

    async def scenario(session):
        session.answer_callback = remembered.append
        hub.go_deaf()
        await refused(session.controls.async_start_timer(0, 5), "not_taking_requests")
        for _exchange in range(8):
            while asyncio.get_running_loop().time() - session._unanswered[0x0E] <= 15:
                await asyncio.sleep(1)
            hub.push(0x88, hub.capabilities)
            await asyncio.sleep(600)
        assert remembered == [False]

    simulate(hub, scenario, known=True)


def test_time_without_reports_does_not_count_as_unanswered():
    hub = SimulatedHub()
    remembered = []

    async def scenario(session):
        session.answer_callback = remembered.append
        hub.silent = True
        await refused(session.controls.async_start_timer(0, 5), "not_taking_requests")
        await asyncio.sleep(2 * socket.ANSWER_MEMORY)
        hub.go_deaf()
        await asyncio.sleep(60)
        assert remembered == []

    simulate(
        hub,
        scenario,
        known=True,
        errors=[SILENCE_ERROR] * int(2 * socket.ANSWER_MEMORY / socket.HUB_SILENCE_LIMIT),
    )


def test_a_read_only_device_that_is_asked_only_once_keeps_its_answer():
    hub = SimulatedHub()
    hub.ignored = {0x0E}
    remembered = []

    async def scenario(session):
        session.answer_callback = remembered.append
        await asyncio.sleep(2 * socket.ANSWER_MEMORY)
        assert hub.reads.count(0x0E) == 1
        assert remembered == []

    simulate(hub, scenario, access=ControlAccess.READ_ONLY, known=True)


def test_a_slow_answer_right_after_a_refusal_is_waited_for():
    hub = SimulatedHub()
    push = hub.push

    async def scenario(session):
        hub.go_deaf()
        await refused(session.controls.async_start_timer(0, 5), "not_taking_requests")
        hub.deaf = False
        hub.push = lambda kind, payload=b"": (
            asyncio.get_running_loop().call_later(9, push, kind, payload)
            if kind == 0x88
            else push(kind, payload)
        )
        started = asyncio.get_running_loop().time()
        await session.controls.async_start_timer(0, 5)
        assert asyncio.get_running_loop().time() - started < 11

    simulate(hub, scenario, known=True)


@pytest.mark.parametrize("expired_poll", [False, True])
def test_a_held_question_after_a_lost_one_is_still_answered_in_time(expired_poll):
    # A real Hub's answer was often held back until the next message was sent to it.
    hub = SimulatedHub()

    async def scenario(session):
        send = hub.send
        questions = []

        if expired_poll:
            # A missing settings reply from long ago cannot still be ahead of us.
            session._unanswered[0x07] = asyncio.get_running_loop().time() - 20

        async def lose_the_first_and_hold_the_second(data):
            if socket.decode_routed_message(data).type_value == 0x0E:
                questions.append(data)
                if len(questions) <= 2:
                    return
                await send(questions[1])
            await send(data)

        hub.send = lose_the_first_and_hold_the_second
        started = asyncio.get_running_loop().time()
        await session.controls.async_start_timer(0, 5)
        assert asyncio.get_running_loop().time() - started < 22
        assert len(questions) == 3
        assert kinds(hub) == [0x02]

    simulate(hub, scenario, known=True)


@pytest.mark.parametrize("previous_expired", [False, True])
def test_only_a_separate_expired_question_restarts_capability_polls(previous_expired):
    hub = SimulatedHub()

    async def scenario(session):
        await asyncio.sleep(45)
        assert session._answers_needed == 0
        loop = asyncio.get_running_loop()
        send = hub.send
        questions = []

        async def queued(data):
            kind = socket.decode_routed_message(data).type_value
            if kind == 0x0E:
                questions.append(loop.time())
                if len(questions) == 1:
                    return
                # Even a small write delay puts this retry past the match window.
                await asyncio.sleep(0.1)
            await send(data)

        hub.send = queued
        hub.ignored = {0x07}
        if previous_expired:
            session._unanswered[0x0E] = loop.time() - 20
        async with session.controls._change_slot():
            await session.async_request_settings_report()
            assert await session.async_takes_requests()
        assert len(questions) == 2
        assert questions[1] - questions[0] == 10
        assert session._answers_needed == (1 if previous_expired else 0)
        hub.ignored.clear()
        await asyncio.sleep(90)
        assert len(questions) == (3 if previous_expired else 2)
        assert session._answers_needed == 0

    simulate(hub, scenario, known=True)


def test_several_answers_to_one_check_count_once():
    hub = SimulatedHub()
    push = hub.push
    answers = []

    async def scenario(session):
        hub.go_deaf()
        await refused(session.controls.async_start_timer(0, 5), "not_taking_requests")
        hub.deaf = False
        asked = hub.reads.count(0x0E)

        def push_late(kind, payload=b""):
            if kind == 0x88:
                asyncio.get_running_loop().call_later(12, answers.append, kind)
                asyncio.get_running_loop().call_later(12, push, kind, payload)
            else:
                push(kind, payload)

        hub.push = push_late
        # As during a change, no routine read is sent in between.
        async with session.controls._change_slot():
            assert await session.async_takes_requests()
            assert session._answers_needed == 1
            assert hub.reads.count(0x0E) - asked == 2
            while len(answers) < 2:
                await asyncio.sleep(1)
        assert session._answers_needed == 1

    simulate(hub, scenario, known=True)


def test_a_damaged_answer_right_before_a_light_change_sends_nothing():
    hub = simulated_grill()

    async def scenario(session):
        good, hub.capabilities = hub.capabilities, hub.capabilities[:-1]
        await refused(session.controls.async_toggle_light(), "light_not_supported")
        assert hub.commands == []
        hub.capabilities = good
        await asyncio.sleep(60)
        await session.controls.async_toggle_light()
        assert len(hub.commands) == 1

    simulate(hub, scenario, known=True, access=ControlAccess.GRILL)


@pytest.mark.parametrize(
    ("lost_after", "reconnects"), [(12, 3), (22, 2)], ids=["before a question", "after the last"]
)
def test_a_connection_replaced_while_asking_is_not_called_unanswered(lost_after, reconnects):
    hub = SimulatedHub()

    async def scenario(session):
        hub.go_deaf()
        asyncio.get_running_loop().call_later(lost_after, hub.frames.put_nowait, OSError("lost"))
        await refused(session.controls.async_start_timer(0, 5), "not_connected")
        assert hub.commands == []

    simulate(
        hub,
        scenario,
        known=True,
        errors=["Weber Cloud connection failed (TimeoutError): offline"] * reconnects,
    )


def test_a_device_that_only_answers_cook_reads_can_still_be_controlled():
    hub = SimulatedHub()
    hub.ignored = {0x07, 0x0E}

    async def scenario(session):
        await session.controls.async_set_probe_target(0, 60)

    simulate(hub, scenario)
    assert kinds(hub) == [0x04, 0x01]


def test_a_target_read_back_after_a_late_report_is_not_confirmed():
    hub = SimulatedHub()

    async def scenario(session):
        controls = session.controls
        changed = asyncio.create_task(controls.async_set_probe_target(0, 60))
        hub.ignored = {0x0B}
        while controls._unmatched is None:
            await asyncio.sleep(0.1)
        controls.invalidate_report()

        def show_target(probes):
            probes[0]["target_temperature_c"] = 60.0

        controls.receive_targets(show_target)
        assert controls._waiting is not None and not controls._waiting[2].done()
        changed.cancel()
        with suppress(asyncio.CancelledError):
            await changed

    simulate(hub, scenario)


def test_a_refused_question_shows_that_requests_arrive():
    hub = SimulatedHub()

    async def scenario(session):
        hub.refused = {0x0E}
        await session.controls.async_start_timer(0, 5)
        assert kinds(hub) == [0x02]

    simulate(hub, scenario)


@pytest.mark.parametrize("command", ["shutdown", "burner off"])
def test_a_deaf_grill_is_still_sent_what_makes_it_safer(command):
    hub = simulated_grill(mode=MANUAL_MODE)

    async def scenario(session):
        controls = session.controls
        hub.go_deaf()
        await asyncio.sleep(1)
        reads = hub.reads.count(0x0E)
        if command == "shutdown":
            controls.prepare_shutdown()
            await refused(controls.async_shut_down(), "shutdown_not_confirmed")
        else:
            controls.prepare_burner_level(0, 0)
            await refused(controls.async_confirm_burner_level(), "burner_not_confirmed")
        assert kinds(hub) == [0x0C]
        assert hub.reads.count(0x0E) == reads

    simulate(hub, scenario, access=ControlAccess.GRILL, override=True)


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
                minimum_f="50",
                maximum_f="194",
            )
        await refused(controls.async_set_probe_target(1, 60), "probe_missing", number="2")
        await refused(controls.async_set_probe_target(9, 60), "probe_missing", number="10")

    simulate(hub, scenario)
    assert hub.commands == []


@pytest.mark.parametrize(
    ("first", "second", "reason"),
    [
        (600, 601, "target_already_reached"),
        (602, 600, "target_already_reached"),
        (None, None, "probe_missing"),
        (32768, 32768, "probe_missing"),
        (600, 599, "report_unclear"),
        (None, 599, "report_unclear"),
        (599, None, "report_unclear"),
        (600, None, "report_unclear"),
        (None, 32768, "report_unclear"),
    ],
)
def test_overlapping_probe_reports_preserve_a_consistent_refusal(first, second, reason):
    hub = SimulatedHub()
    probe = hub.probes[0]
    report = hub.report

    async def scenario(session):
        await session.controls.async_set_probe_target(0, 70)
        probe.update(temperature=first, extra=probe_times(600000, 1000))

        def burst():
            report()
            probe.update(temperature=second, extra=probe_times(599000, 2000))
            report()

        with patch.object(hub, "report", burst):
            details = {} if reason == "report_unclear" else {"number": "1"}
            await refused(session.controls.async_set_probe_target(0, 60), reason, **details)
        assert kinds(hub) == [4, 1]
        assert probe["state"] == ACTIVE

    simulate(hub, scenario, known=True)


def test_a_target_the_probe_has_reached_is_refused_and_the_old_one_kept():
    """A real Hub accepted a target like this and dropped it at once."""

    hub = SimulatedHub()

    async def scenario(session):
        controls = session.controls
        await controls.async_set_probe_target(0, 60)
        hub.probes[0]["temperature"] = 500
        for value in (20, 50):
            await refused(
                controls.async_set_probe_target(0, value), "target_already_reached", number="1"
            )
        assert hub.probes[0]["state"] == ACTIVE
        assert len(hub.commands) == 2
        await controls.async_set_probe_target(0, 50.1)

    simulate(hub, scenario)


@pytest.mark.parametrize("version", [9, 10, 11])
@pytest.mark.parametrize("delay", [0.2, 2, 12])
def test_a_target_starts_only_once_the_hub_has_stored_it(version, delay):
    """A real Hub stored the plan but ignored a start sent straight after it."""

    hub = SimulatedHub(version)
    hub.store_delay = delay

    async def scenario(session):
        controls = session.controls
        for celsius in (60, 70):
            await controls.async_set_probe_target(0, celsius)
            assert hub.probes[0]["state"] == ACTIVE
        assert kinds(hub) == [0x04, 0x01, 0x01, 0x04, 0x01]
        assert (controls.confirmed_changes, controls.unconfirmed_changes) == (3, 0)

    simulate(hub, scenario)


def test_a_target_stored_too_late_is_reported_and_can_be_set_again_or_cleared():
    """The start is ignored, which leaves a stored target that never runs."""

    hub = SimulatedHub()

    async def scenario(session):
        controls = session.controls
        for changes in range(2):
            hub.store_delay = 20
            await refused(controls.async_set_probe_target(0, 60), "not_confirmed")
            assert kinds(hub) == [0x04, 0x01]
            assert hub.probes[0]["state"] == READY
            hub.store_delay = 0.2
            if changes:
                await controls.async_clear_probe_target(0)
                assert hub.probes[0]["state"] == PROBED
            else:
                await controls.async_set_probe_target(0, 70)
                assert hub.probes[0]["state"] == ACTIVE
                await controls.async_clear_probe_target(0)
            hub.commands.clear()

    simulate(hub, scenario)


@pytest.mark.parametrize("replacing", [False, True])
def test_a_late_probe_read_confirms_the_start_after_waiting_for_storage(replacing):
    """A Hub can report a running plan before it reports the temperature for it."""

    hub = SimulatedHub()

    async def scenario(session):
        controls = session.controls
        if replacing:
            await controls.async_set_probe_target(0, 60)
        hub.commands.clear()
        hub.reads.clear()
        hub.reports_stored_plan = False
        loop = asyncio.get_running_loop()
        change = hub.session
        send = hub.send

        def start_later(action, *args):
            if action != 2:
                change(action, *args)
                return

            def activate():
                change(action, *args)
                hub.report()

            loop.call_later(22, activate)

        async def read_later(data):
            if socket.decode_routed_message(data).type_value == 0x0B:
                loop.call_later(11, hub.process, data)
            else:
                await send(data)

        hub.session = start_later
        hub.send = read_later
        started = loop.time()
        await controls.async_set_probe_target(0, 70)
        assert loop.time() - started == pytest.approx(15 + 22 + 11, abs=1.6)
        assert kinds(hub) == ([0x01] if replacing else []) + [0x04, 0x01]
        assert hub.reads.count(0x0B) == 1
        assert controls.confirmed_changes == (3 if replacing else 1)
        assert controls.unconfirmed_changes == 0

    simulate(hub, scenario, known=True)


@pytest.mark.parametrize("ready_after", [1.25, 14.9, None])
def test_plan_wait_observes_pushes_between_reads_and_stops_at_its_deadline(ready_after):
    hub = SimulatedHub()
    hub.reports_stored_plan = False
    send = hub.send
    writes = []

    def push():
        if ready_after is not None:
            hub.reports_stored_plan = True
            hub.store(0, *hub.plans[0])
        hub.report()

    async def send_and_report(data):
        kind = socket.decode_routed_message(data).type_value
        loop = asyncio.get_running_loop()
        await send(data)
        if kind == 0x04:
            writes.append(loop.time())
            loop.call_later(ready_after or 14.9, push)
        elif kind == 0x01:
            writes.append(loop.time())
            hub.report()
        elif kind == 0x05 and len(writes) == 1:
            # Only the first request gets an answer. The next report is unsolicited.
            hub.ignored = {0x05}

    hub.send = send_and_report

    async def scenario(session):
        await session.controls.async_set_probe_target(0, 60)
        assert writes[1] - writes[0] == pytest.approx(ready_after or 15)
        assert kinds(hub) == [0x04, 0x01]

    simulate(hub, scenario, known=True)


@pytest.mark.parametrize("reply", ["held", "late", "silent", "cook_only", "different_target"])
def test_target_read_after_a_repeated_question_keeps_the_original_deadline(reply):
    # The running plan and its value arrive separately. Only the latter can
    # confirm the target. A response tied to elapsed time can still be too late.
    hub = SimulatedHub()
    hub.reports_stored_plan = False
    questions = []
    starts = []
    programs = []
    following = []

    async def send(data):
        loop = asyncio.get_running_loop()
        kind = socket.decode_routed_message(data).type_value
        if kind == 0x0E:
            questions.append(data)
            if len(questions) == 2:
                loop.call_later(0.1, hub.process, data)
        elif kind == 0x01:
            starts.append(loop.time())
            loop.call_later(31.5, hub.process, data)
            loop.call_later(31.5, hub.report)
        elif kind == 0x0B:
            programs.append((loop.time(), data))
            if reply != "cook_only":
                loop.call_later(0.04, hub.push, 0x83, tlv(4, hub.cloud))
            loop.call_later(0.1, hub.report)
            if reply == "different_target":
                plan, steps = hub.plans[0]
                other = steps.replace((606).to_bytes(2, "little"), (700).to_bytes(2, "little"))
                assert other != steps
                hub.plans[0] = (plan, other)
                loop.call_later(2.5, hub.process, data)
            if reply == "late":
                loop.call_later(21.5, hub.process, data)
        elif kind == 0x05 and programs:
            following.append(loop.time() - programs[0][0])
            if reply == "held" and len(following) == 2:
                loop.call_later(0.1, hub.process, programs[0][1])
            elif reply != "silent":
                loop.call_later(0.1, hub.report)
        else:
            loop.call_later(0.4, hub.process, data)

    async def scenario(session):
        hub.send = send
        change = session.controls.async_set_probe_target(0, 60.6)
        if reply == "held":
            await change
            assert session.controls.confirmed_changes == 1
        else:
            await refused(change, "not_confirmed")
            assert asyncio.get_running_loop().time() - starts[0] == pytest.approx(45, abs=0.5)
        assert len(questions) == 2 and kinds(hub) == [0x04, 0x01]
        assert len(programs) == 1
        # Each message can release the held value, but their number stays bounded.
        assert 1 <= len(following) <= 2 * socket.MAX_EXTRA_READS
        assert all(b - a > 0.24 for a, b in pairwise(following))
        if reply == "late":
            await asyncio.sleep(12)
            assert session.program_read_counts["matched"] == 1
            assert session.controls.confirmed_changes == 0
            assert kinds(hub) == [0x04, 0x01]

    simulate(hub, scenario, known=True)


@pytest.mark.parametrize("ready", [True, False])
def test_a_missing_target_value_cannot_keep_confirmation_open(ready):
    hub = SimulatedHub()
    hub.reports_stored_plan = ready
    hub.ignored = {0x0B}
    send = hub.send

    async def slow_write(data):
        if socket.decode_routed_message(data).type_value == 0x04:
            await asyncio.sleep(2)
        await send(data)

    hub.send = slow_write

    async def scenario(session):
        loop = asyncio.get_running_loop()
        started = loop.time()
        await refused(session.controls.async_set_probe_target(0, 60), "not_confirmed")
        # The first write still counts. Only time spent waiting for storage is separate.
        assert loop.time() - started == pytest.approx(45 if ready else 60, abs=1)
        assert kinds(hub) == [0x04, 0x01]
        assert hub.reads.count(0x0B) == 1
        assert not session.controls.changing

    simulate(hub, scenario, known=True)


def test_a_device_that_never_reports_a_stored_plan_is_still_started():
    hub = SimulatedHub()
    hub.reports_stored_plan = False

    async def scenario(session):
        started = asyncio.get_running_loop().time()
        await session.controls.async_set_probe_target(0, 60)
        assert 15 <= asyncio.get_running_loop().time() - started < 20
        assert kinds(hub) == [0x04, 0x01]

    simulate(hub, scenario)


def test_a_stored_target_is_not_read_until_it_runs():
    """A device may refuse to read a target that has not started."""

    hub = SimulatedHub()
    hub.store_delay = 2
    send = hub.send

    async def refuse_early_reads(data) -> None:
        hub.refused = set() if hub.probes[0]["state"] == ACTIVE else {0x0B}
        await send(data)

    hub.send = refuse_early_reads

    async def scenario(session):
        await session.controls.async_set_probe_target(0, 60)
        assert kinds(hub) == [0x04, 0x01]
        assert hub.reads.count(0x0B) == 1

    simulate(hub, scenario)


@pytest.mark.parametrize("early", ["previous plan", "guided", "same clock"])
def test_only_a_fresh_report_of_the_replacement_prompts_a_target_read(early):
    hub = SimulatedHub()

    async def scenario(session):
        controls = session.controls
        await controls.async_set_probe_target(0, 60)
        previous = dict(hub.probes[0])
        hub.reads.clear()
        change = hub.session

        def start(action, slot, *args):
            change(action, slot, *args)
            if action != 2:
                return
            running = hub.probes[slot]
            if early == "previous plan":
                hub.probes[slot] = previous
            elif early == "guided":
                hub.probes[slot] = dict(running, program=GUIDED)
            else:
                hub.uptime -= 1
            hub.report()
            hub.probes[slot] = running
            # Until the new plan is visible a program read can be refused.
            hub.ignored.add(0x05)
            hub.refused.add(0x0B)
            asyncio.get_running_loop().call_later(0.25, show_replacement)

        def show_replacement():
            hub.refused.clear()
            hub.report()

        hub.session = start
        await controls.async_set_probe_target(0, 70)
        assert hub.reads.count(0x0B) == 1
        assert kinds(hub) == [0x04, 0x01, 0x01, 0x04, 0x01]
        assert controls.confirmed_changes == 3

    simulate(hub, scenario, known=True)


def test_a_stored_plan_reported_as_primed_is_started_after_the_wait():
    hub = SimulatedHub()
    store = hub.store

    def primed(slot, *plan) -> None:
        store(slot, *plan)
        hub.probes[slot]["state"] = 3

    hub.store = primed

    async def scenario(session):
        await session.controls.async_set_probe_target(0, 60)
        assert kinds(hub) == [0x04, 0x01]

    simulate(hub, scenario)


def test_one_lost_report_does_not_use_up_the_wait_for_the_stored_plan():
    """The connection asks again by itself when a report is lost."""

    hub = SimulatedHub()
    apply = hub.apply

    def lose_the_next_report(kind, payload) -> None:
        apply(kind, payload)
        if kind == 0x04:
            hub.ignored.add(0x05)
            asyncio.get_running_loop().call_later(5, hub.ignored.clear)

    hub.apply = lose_the_next_report

    async def scenario(session):
        started = asyncio.get_running_loop().time()
        await session.controls.async_set_probe_target(0, 60)
        assert 10 <= asyncio.get_running_loop().time() - started < 14
        assert kinds(hub) == [0x04, 0x01]

    simulate(hub, scenario)


@pytest.mark.parametrize("fault", ["plan", "program"])
def test_another_plan_waiting_in_the_slot_is_never_started(fault):
    hub = SimulatedHub()
    store = hub.store

    def another(slot, *plan) -> None:
        store(slot, *plan)
        hub.probes[slot].update({"plan": 9} if fault == "plan" else {"program": GUIDED})

    hub.store = another

    async def scenario(session):
        await refused(session.controls.async_set_probe_target(0, 60), "not_confirmed")
        assert kinds(hub) == [0x04]

    simulate(hub, scenario)


@pytest.mark.parametrize("state", [3, 4])  # Primed and ready.
def test_a_target_that_is_stored_but_not_started_is_not_confirmed(state):
    hub = SimulatedHub()

    async def scenario(session):
        original = hub.session

        def stored_only(action, slot, *rest):
            original(action, slot, *rest)
            hub.probes[slot]["state"] = state

        with patch.object(hub, "session", stored_only):
            await refused(session.controls.async_set_probe_target(0, 60), "not_confirmed")

    simulate(hub, scenario)


@pytest.mark.parametrize("replacing", [False, True])
def test_a_change_that_was_never_sent_says_so_and_is_counted_apart(replacing):
    hub = SimulatedHub()

    async def scenario(session):
        controls = session.controls
        if replacing:
            await controls.async_set_probe_target(0, 60)
        send, sent = session.async_send_cook_command, len(hub.commands)

        async def goes_away(command):
            if not isinstance(command, RemoveProbeTarget):
                session._hub_away = True
            await send(command)

        with patch.object(session, "async_send_cook_command", goes_away):
            reason = "target_not_replaced" if replacing else "not_connected"
            await refused(controls.async_set_probe_target(0, 70), reason)
        assert len(hub.commands) == sent + replacing
        assert (controls.unsent_changes, controls.unconfirmed_changes) == (1, 0)

    simulate(hub, scenario)


@pytest.mark.parametrize("access", [ControlAccess.READ_ONLY, ControlAccess.CONTROLS])
def test_lost_capabilities_are_asked_for_less_and_less_often_unless_read_only(access):
    hub = SimulatedHub()
    hub.ignored = {0x0E}

    async def scenario(session):
        asked = [hub.reads.count(0x0E)]
        for _ in range(4):
            await asyncio.sleep(1200)
            asked.append(hub.reads.count(0x0E))
        more = [after - before for before, after in pairwise(asked)]
        if access is ControlAccess.READ_ONLY:
            assert more == [0, 0, 0, 0]
        else:
            # It never gives up, and settles at one every five minutes or so.
            assert more[0] > more[1]
            assert all(3 <= count <= 5 for count in more[1:])
        assert not session.capabilities_received

    simulate(hub, scenario, access=access)


def test_a_grill_that_refuses_the_question_is_not_asked_again_until_it_restarts():
    hub = simulated_grill(10)
    hub.ignored = {0x0E}

    async def scenario(session):
        # No other version is left to try.
        hub.push(0x87, b"\x00\x01\x00")
        await asyncio.sleep(1)
        asked = hub.reads.count(0x0E)
        await asyncio.sleep(1200)
        assert hub.reads.count(0x0E) == asked
        assert not session.capabilities_received
        assert not session.controls.reported.light
        hub.ignored = set()
        hub.boot += 1
        hub.report()
        await asyncio.sleep(120)
        assert hub.reads.count(0x0E) > asked
        assert session.controls.reported.light

    rejected = "The hub rejected the cloud request."
    failure = f"Weber Cloud connection failed (WeberCloudRequestRejected): {rejected}"
    simulate(hub, scenario, errors=[failure], **GRILL)


@pytest.mark.parametrize("damaged_later", [False, True])
def test_a_damaged_answer_grants_nothing_and_is_asked_for_again(damaged_later):
    hub = simulated_grill(mode=MANUAL_MODE)
    clear, damaged = hub.capabilities, hub.capabilities + b"\x0d"
    hub.capabilities = clear if damaged_later else damaged

    async def scenario(session):
        controls = session.controls
        assert controls.burners_supported is damaged_later
        if damaged_later:
            hub.capabilities = damaged
            hub.push(0x88, damaged)
        await asyncio.sleep(120)
        assert not session.capabilities_received
        assert not controls.burners_supported and not controls.reported.light
        await refused(change_burner(session, 0, 6), "burner_not_supported")
        hub.capabilities = clear
        await asyncio.sleep(400)
        assert session.capabilities_received
        assert controls.burners_supported and controls.reported.light

    simulate(hub, scenario, **OVERRIDE)
    assert hub.commands == []


@pytest.mark.parametrize("lost", [1, 2, 5])
def test_controls_come_back_after_a_restart_however_many_answers_are_lost(lost):
    hub = simulated_grill(mode=MANUAL_MODE)

    async def scenario(session):
        controls = session.controls
        assert controls.burners_supported and controls.reported.light
        hub.ignored = {0x0E}
        hub.boot += 1
        hub.report()
        before = hub.reads.count(0x0E)
        async with asyncio.timeout(3600):
            while hub.reads.count(0x0E) < before + lost:
                await asyncio.sleep(1)
        # What the grill can do is unknown, so nothing optional is sent.
        assert not session.capabilities_received
        assert not controls.burners_supported and not controls.reported.shutdown
        await refused(change_burner(session, 0, 6), "burner_not_supported")
        assert hub.commands == []
        hub.ignored = set()
        await asyncio.sleep(400)
        assert session.capabilities_received
        assert hub.commands == []
        await change_burner(session, 0, 6)
        asked = hub.reads.count(0x0E)
        await asyncio.sleep(1200)
        assert hub.reads.count(0x0E) == asked

    simulate(hub, scenario, **OVERRIDE)
    assert kinds(hub) == [0x0C]


@pytest.mark.parametrize(
    ("reported", "expected"),
    [
        (b"", (155, 1045)),
        (limit(-400, 5000), (0, 3000)),
        (limit(4000, 5000), None),
    ],
)
def test_reported_limits_never_exceed_the_fixed_ceiling(reported, expected):
    hub = SimulatedHub()
    hub.capabilities = reported

    async def scenario(session):
        limits = session.controls.limits(0)
        assert (limits and (limits.minimum_dc, limits.maximum_dc)) == expected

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
        for change in (controls.async_start_timer(0, 5), controls.async_cancel_timer(0)):
            await refused(change, "timer_state_unknown", number="1")

    simulate(hub, scenario)
    assert hub.commands == []


@pytest.mark.parametrize("wireless", [False, True])
@pytest.mark.parametrize("returns", [False, True])
def test_a_disappearing_probe_stops_the_clear_without_closing_the_socket(wireless, returns):
    hub = SimulatedHub()
    probe = hub.probes[0]
    if wireless:
        probe["extra"] = wireless_readings() + tlv(22, b"\x32")
    report = hub.report

    def burst():
        hub.report = report
        report()
        del hub.probes[0]
        report()
        if returns:
            hub.probes[0] = probe
            report()

    async def scenario(session):
        controls = session.controls
        await controls.async_set_probe_target(0, 60)
        hub.report = burst
        await refused(controls.async_clear_probe_target(0), "report_unclear")
        assert kinds(hub) == [4, 1]
        assert session._connection is hub
        await controls.async_start_timer(0, 7)
        assert kinds(hub) == [4, 1, 2]

    simulate(hub, scenario, known=True)


@pytest.mark.parametrize("wireless", [False, True])
@pytest.mark.parametrize(
    ("first", "second", "clear"),
    [
        (None, None, True),
        (32768, 32768, True),
        (None, 32768, False),
        (32768, None, False),
        (None, 250, False),
        (250, None, False),
        (250, 32768, False),
        (32768, 250, False),
    ],
)
def test_clear_requires_consistent_probe_presence_during_progress(wireless, first, second, clear):
    hub = SimulatedHub()
    probe = hub.probes[0]
    identity = wireless_readings() if wireless else b""
    probe["extra"] = identity
    report = hub.report

    def burst():
        hub.report = report
        probe.update(temperature=first, extra=identity + probe_times(600000, 1000))
        report()
        probe.update(temperature=second, extra=identity + probe_times(599000, 2000))
        report()

    async def scenario(session):
        controls = session.controls
        await controls.async_set_probe_target(0, 60)
        hub.report = burst
        change = controls.async_clear_probe_target(0)
        if clear:
            await change
            assert kinds(hub) == [4, 1, 1]
            assert controls.confirmed_changes == 2
        else:
            await refused(change, "report_unclear")
            assert kinds(hub) == [4, 1]
            assert probe["state"] == ACTIVE

    simulate(hub, scenario, known=True)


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
        assert asyncio.get_running_loop().time() - started == pytest.approx(45, abs=0.5)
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


def test_a_refused_plan_is_not_started_and_late_errors_are_not_failed_reads():
    hub = SimulatedHub(9)
    hub.refused = {0x04}

    async def scenario(session):
        await refused(session.controls.async_set_probe_target(0, 60), "not_confirmed")
        hub.push(0x87, b"\x01")
        await asyncio.sleep(1)
        assert kinds(hub) == [0x04]
        assert session.message_version == 9
        await asyncio.sleep(30)
        hub.push(0x87)
        await asyncio.sleep(1)

    # Reading failures would be reported here.
    simulate(hub, scenario)


def test_an_error_long_after_a_change_is_a_reading_failure_again():
    hub = SimulatedHub()

    async def scenario(session):
        await session.controls.async_start_timer(0, 5)
        await asyncio.sleep(51)
        hub.push(0x87, b"\x00\x01\x00")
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

    errors = [SILENCE_ERROR] if change == "silent" else []
    simulate(hub, scenario, errors=errors)
    assert hub.commands == []


def test_a_closed_socket_ends_the_change_and_is_never_reopened_for_it():
    hub = SimulatedHub()
    hub.ignored = {0x02}

    async def scenario(session):
        change = asyncio.create_task(session.controls.async_start_timer(0, 5))
        await asyncio.sleep(0.4)
        hub.frames.put_nowait(ConnectionResetError())
        await refused(change, "not_confirmed")
        await refused(session.controls.async_start_timer(0, 5), "not_connected")
        with pytest.raises(CommandNotSentError):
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
        assert results[0] is None
        for error in results[1:]:
            assert isinstance(error, CookControlError) and error.reason == "change_busy"
        assert kinds(hub) == [0x02]
        await controls.async_set_probe_target(0, 60)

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
        await refused(controls.async_set_display_name(""), "name_invalid")

    simulate(hub, scenario)
    assert kinds(hub) == [0x09] * 3


@pytest.mark.parametrize(
    ("key", "tag", "choice", "wanted", "other"),
    [
        ("display_name", 7, "Patio", b"Patio", b"Hub"),
        ("temperature_unit", 6, "fahrenheit", b"\x01", b"\x00"),
        ("display_content", 22, "both", b"\x03", b"\x01"),
    ],
)
@pytest.mark.parametrize("changed_away", [False, True])
def test_setting_uses_the_latest_explicit_value_after_waiting_for_space(
    key, tag, choice, wanted, other, changed_away
):
    hub = SimulatedHub()
    hub.capabilities = capabilities(interfaces=0, grill_limits=())
    hub.settings[tag] = wanted if changed_away else other

    async def scenario(session):
        change = getattr(session.controls, f"async_set_{key}")
        reserve = session.async_reserve_command

        async def wait():
            # Another controller changes this setting, then the Hub
            # sends a partial status that says nothing about it.
            hub.settings[tag] = other if changed_away else wanted
            hub.push(0x83, tlv(tag, hub.settings[tag]))
            hub.push(0x83, tlv(17, hub.power))
            await asyncio.sleep(1)
            await reserve()

        with patch.object(session, "async_reserve_command", wait):
            await change(choice)
        assert hub.settings[tag] == wanted
        assert kinds(hub) == ([0x09] if changed_away else [])
        assert session.controls.confirmed_changes == int(changed_away)

    simulate(hub, scenario, known=True)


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


class SlowHub(SimulatedHub):
    """A Hub with a finite inbox and one worker, independent of pushed reports."""

    def __init__(self, delay: float = 4.0) -> None:
        super().__init__()
        self.delay = delay
        self.inbox: asyncio.Queue[bytes] = asyncio.Queue(maxsize=3)
        self.dropped: list[int] = []
        self.issued: list[bytes] = []
        self.processed: list[bytes] = []

    async def send(self, data: bytes) -> None:
        try:
            self.issued.append(data)
            self.inbox.put_nowait(data)
        except asyncio.QueueFull:
            self.dropped.append(socket.decode_routed_message(data).type_value)

    def push_reports(self, interval: float, first: float) -> None:
        """Send cook reports independently of queued reads."""

        loop = asyncio.get_running_loop()

        def push():
            self.report()
            loop.call_later(interval, push)

        loop.call_later(first, push)

    async def work(self, *, quick_status: bool = False) -> None:
        while True:
            data = await self.inbox.get()
            quick = quick_status and socket.decode_routed_message(data).type_value in (0x07, 0x0E)
            await asyncio.sleep(0.2 if quick else self.delay)
            await super().send(data)
            self.processed.append(data)

    async def verify_delivery(self):
        """Allow one in-flight message and a full inbox to finish, including trailing reads."""
        sent = self.issued.copy()
        await asyncio.sleep((1 + self.inbox.maxsize) * self.delay + 0.1)
        assert sent and self.processed[: len(sent)] == sent
        assert not self.dropped


@pytest.mark.parametrize("access", [ControlAccess.CONTROLS, ControlAccess.READ_ONLY])
@pytest.mark.parametrize(("speed", "expired"), [(7, 0), (9.5, 0), (9.6, 0), (10.2, 1), (12, 1)])
def test_slow_subscription_drains_during_idle_polling(access, speed, expired):
    hub = SlowHub(speed)

    async def scenario(session):
        worker = asyncio.create_task(hub.work())
        await asyncio.sleep(900)
        assert session.cook_commands_ready
        assert hub.reads.count(0x07) > 1
        assert not hub.commands
        await hub.verify_delivery()
        worker.cancel()

    simulate(hub, scenario, known=True, access=access, errors=[SILENCE_ERROR] * expired)


def test_a_slow_hub_confirms_every_change_and_loses_no_message():
    hub = SlowHub()

    async def scenario(session):
        controls = session.controls
        worker = asyncio.create_task(hub.work())
        await asyncio.sleep(60)
        assert not hub.dropped
        for name in ("Patio", "Hub"):
            await controls.async_set_display_name(name)
        for unit in ("fahrenheit", "celsius"):
            await controls.async_set_temperature_unit(unit)
        await controls.async_start_timer(0, 5)
        await controls.async_cancel_timer(0)
        await controls.async_set_probe_target(0, 60)
        await controls.async_clear_probe_target(0)
        assert (controls.confirmed_changes, controls.unconfirmed_changes) == (8, 0)
        assert hub.dropped == []
        assert not controls.changing
        reads = len(hub.reads)
        await asyncio.sleep(60)
        assert 0x07 in hub.reads[reads:]  # Normal reading goes on afterwards.
        await hub.verify_delivery()
        worker.cancel()

    simulate(hub, scenario)


@pytest.mark.parametrize("late_by", [0, 1])
def test_deferring_a_control_read_cannot_spin_the_receive_loop(late_by):
    hub = SimulatedHub()

    async def scenario(session):
        loop = asyncio.get_running_loop()
        receive = session._async_receive_until
        windows = []

        async def record(connection, deadline):
            windows.append((loop.time(), deadline))
            # Bound the test even if a future regression stops the virtual clock.
            assert len(windows) < 5
            return await receive(connection, deadline)

        session._async_receive_until = record
        session._answer_delays.extend((1, 1))
        hub.ignored = {0x07, 0x05}
        async with session.controls._change_slot(), session.extra_status_reads():
            await asyncio.sleep(8.5)
            await session.async_request_settings_report()
            await asyncio.sleep(6)
            # The settings request is pending when the cook poll comes due.
            # Exercise both the boundary and an event loop that wakes late.
            loop.now += late_by
            now = loop.time()
            assert now - session._cook_activity_at >= socket.STATUS_INTERVAL
            assert session._slow_receiver and 0x07 in session._unanswered
            sent = len(hub.reads)
            await session.async_request_cook_report()
            assert len(hub.reads) == sent
            await asyncio.sleep(7)
            # The receive loop owns its own poll. It sends once, then sleeps.
            assert hub.reads[sent:] == [0x05]
            assert len(windows) == 2
            assert windows[-1] == (now, now + socket.STATUS_INTERVAL)

    simulate(hub, scenario, known=True)


@pytest.mark.parametrize("setting", [False, True])
@pytest.mark.parametrize("outcome", ["confirmed", "late report", "stuck", "not confirmed"])
def test_a_late_fresh_report_leaves_only_the_existing_command_budget(setting, outcome):
    hub = SimulatedHub()
    kind = 0x07 if setting else 0x05

    async def scenario(session):
        loop = asyncio.get_running_loop()
        began = loop.time()
        reads = []
        commands = []
        reserve = session.async_reserve_command
        send = hub.send
        if outcome == "not confirmed":
            hub.apply = lambda _kind, _data: None

        async def hold(data):
            if socket.decode_routed_message(data).type_value == kind:
                if not reads:
                    delay = 21 if outcome == "late report" else 18
                    loop.call_later(delay, hub.process, data)
                reads.append(loop.time())
                if not hub.commands:
                    return
            if socket.decode_routed_message(data).type_value not in READS:
                commands.append(loop.time() - began)
            await send(data)

        async def wait():
            await asyncio.sleep(30 if outcome == "stuck" else 5)
            await reserve()

        hub.send = hold
        with patch.object(session, "async_reserve_command", wait):
            controls = session.controls
            change = (
                controls.async_set_display_name("Patio")
                if setting
                else controls.async_start_timer(0, 7)
            )
            if outcome == "confirmed":
                await change
                assert kinds(hub) == [9 if setting else 2]
                assert controls.confirmed_changes == 1
                assert commands == pytest.approx([23.25])
            elif outcome == "not confirmed":
                await refused(change, "not_confirmed")
                assert kinds(hub) == [9 if setting else 2]
                assert commands == pytest.approx([23.25])
                assert loop.time() - began == pytest.approx(20 + 45)
            else:
                await refused(change, "setting_unreadable" if setting else "not_connected")
                assert not hub.commands
                assert loop.time() - began == pytest.approx(
                    20 if outcome == "late report" else 38.25
                )

    simulate(hub, scenario, known=True)


@pytest.mark.parametrize(
    ("delay", "start"),
    [
        (0.2, 60),
        (4.4, 60),
    ],
)
def test_one_lost_settings_read_still_gets_a_retry_before_the_deadline(delay, start):
    hub = SlowHub(delay)

    async def scenario(session):
        worker = asyncio.create_task(hub.work())
        await asyncio.sleep(start)
        send = hub.send
        reads = []

        async def lose_first_read(data):
            if socket.decode_routed_message(data).type_value == 0x07:
                reads.append(asyncio.get_running_loop().time())
                if len(reads) == 1:
                    return
            await send(data)

        hub.send = lose_first_read
        await session.controls.async_set_display_name("Patio")
        assert len(reads) >= 3  # Lost read, retry and confirmation.
        assert 10 <= reads[1] - reads[0] < 20
        assert kinds(hub) == [0x09]
        assert hub.settings[7] == b"Patio"
        await hub.verify_delivery()
        worker.cancel()

    simulate(hub, scenario, known=True)


@pytest.mark.parametrize("probe", [False, True])
@pytest.mark.parametrize(
    ("latency", "push"),
    [(0, False), (0.2, False), (0.7, False), (1.0, False), (2.0, False), (0.1, True)],
)
def test_steady_hub_can_report_the_change_on_the_second_read(probe, latency, push):
    hub = SimulatedHub()
    hub.store_delay = 1.0

    async def scenario(session):
        loop = asyncio.get_running_loop()
        sent = []

        async def send(data):
            kind = socket.decode_routed_message(data).type_value
            sent.append((kind, loop.time()))
            if push and kind in (0x02, 0x04):
                # A second old report arrives between the reply and the next read.
                loop.call_later(1, hub.report)
            loop.call_later(latency, hub.process, data)

        hub.send = send
        if probe:
            await session.controls.async_set_probe_target(0, 60)
            assert kinds(hub) == [0x04, 0x01]
        else:
            apply = hub.apply

            def apply_later(kind, payload):
                loop.call_later(1, apply, kind, payload)

            hub.apply = apply_later
            await session.controls.async_start_timer(0, 5)
            assert kinds(hub) == [0x02]
        # The first report still shows the old state. Retry on the usual cadence.
        command = next(i for i, (kind, _) in enumerate(sent) if kind not in READS)
        reads = [at for kind, at in sent[command:] if kind == 0x05]
        assert reads[1] - reads[0] == pytest.approx((1 if probe else 3) + latency)
        assert session.controls.confirmed_changes == 1

    simulate(hub, scenario, known=True)


def test_pushes_during_target_removal_do_not_delay_the_new_plan():
    hub = SimulatedHub()

    async def scenario(session):
        await session.controls.async_set_probe_target(0, 60)
        loop = asyncio.get_running_loop()
        apply = hub.apply

        def remove_later(kind, payload):
            if kind == 0x01 and hub.probes[0]["state"] == ACTIVE:
                # The old target is reported twice more before removal completes.
                loop.call_later(0.1, hub.report)
                loop.call_later(0.2, hub.report)
                loop.call_later(0.3, apply, kind, payload)
                loop.call_later(0.4, hub.report)
                return
            apply(kind, payload)

        hub.apply = remove_later
        hub.store_delay = 0.5
        started = loop.time()
        await session.controls.async_set_probe_target(0, 70)
        # Nine more messages, spaced apart, take the rest of the time.
        assert loop.time() - started < 1.4 + 9 * socket.SEND_SPACING
        assert kinds(hub) == [0x04, 0x01, 0x01, 0x04, 0x01]

    simulate(hub, scenario, known=True)


@pytest.mark.parametrize("slowdown", ["steady", "before check", "after check"])
@pytest.mark.parametrize(("push_interval", "first_push"), [(1.0, 0.2), (1.2, 0.2), (2.5, 1.55)])
@pytest.mark.parametrize("delay", [4.0, 4.4])
@pytest.mark.parametrize("probe", [False, True])
def test_slow_hub_pushing_reports_does_not_lose_reads_or_commands(
    slowdown, push_interval, first_push, delay, probe
):
    check_slow_changes(slowdown, push_interval, first_push, delay, probe)


@pytest.mark.parametrize(
    ("slowdown", "push_interval", "first_push", "delay", "probe"),
    [
        ("steady", 3.9, 1, 3, False),
        ("before check", 5, 1, 3, True),
        ("before check", 7, 1, 4, True),
        ("before check", 8, 1, 3, True),
        ("before check", 5, 1, 3, False),
        ("before check", 7, 1, 4, False),
        ("quick status", 5, 0.6, 4.4, True),
        ("quick status", 7, 0.6, 4.4, True),
    ],
)
def test_matching_push_and_reply_do_not_refuse_the_change(
    slowdown, push_interval, first_push, delay, probe
):
    # Each of these timings used to reject a valid change when a pushed report
    # and a reply agreed on everything except the advancing device clock.
    check_slow_changes(slowdown, push_interval, first_push, delay, probe)


def check_slow_changes(slowdown, push_interval, first_push, delay, probe, *, start=60):
    hub = SlowHub(delay if slowdown == "steady" else 0.2)

    async def scenario(session):
        worker = asyncio.create_task(hub.work(quick_status=slowdown == "quick status"))
        if slowdown == "during poll":
            # The last settings read starts half a second before the change.
            asyncio.get_running_loop().call_later(start - 0.6, setattr, hub, "delay", delay)
        await asyncio.sleep(start)
        # Count losses from connection onward. Some devices slow down just
        # as the change begins.
        loop = asyncio.get_running_loop()
        if slowdown == "after check":
            # The first question is already being processed at the original speed.
            loop.call_later(0.1, setattr, hub, "delay", delay)
        else:
            hub.delay = delay

        hub.push_reports(push_interval, first_push)
        if probe:
            await session.controls.async_set_probe_target(0, 60)
            await session.controls.async_clear_probe_target(0)
            assert kinds(hub) == [0x04, 0x01, 0x01]
        else:
            await session.controls.async_start_timer(0, 5)
            await session.controls.async_cancel_timer(0)
            assert kinds(hub) == [0x02, 0x02]
        assert session.controls.confirmed_changes == 2
        await hub.verify_delivery()
        worker.cancel()

    simulate(hub, scenario, known=True)


def report_on_same_tick(hub, report, sequence=8):
    """Repeat the device clock with a distinct envelope, bypassing wire deduplication."""

    hub.uptime -= 1
    with patch.object(hub, "push", partial(hub.push, sequence=sequence)):
        report()


def repeat_report(hub, count, *, same_tick=False):
    """Deliver several cook reports before the waiting task runs again."""

    report = hub.report

    def burst():
        report()
        for i in range(count - 1):
            if same_tick:
                report_on_same_tick(hub, report, 8 + i)
            else:
                report()

    return patch.object(hub, "report", burst)


@pytest.mark.parametrize("slot", [0, 1])
def test_a_probe_reading_cannot_veto_a_timer_start(slot):
    hub = SimulatedHub()
    report = hub.report

    def two_reports():
        report()
        # The same burst as the refused start, with a synthetic probe change.
        hub.probes[0]["temperature"] += 1
        hub.uptime += 258
        report()

    async def scenario(session):
        with patch.object(hub, "report", two_reports):
            await session.controls.async_start_timer(slot, 7)
        assert kinds(hub) == [2]
        assert hub.timers[slot][0] == ACTIVE
        assert session.controls.confirmed_changes == 1

    simulate(hub, scenario, known=True)


def test_another_timer_and_probe_can_update_during_a_target_read():
    hub = SimulatedHub()
    report = hub.report
    hub.probes[1] = hub.free_probe()

    def two_reports():
        report()
        hub.timers[0] = (ACTIVE, 300000 - hub.uptime, hub.uptime)
        hub.probes[0]["temperature"] += 1
        report()

    async def scenario(session):
        with patch.object(hub, "report", two_reports):
            await session.controls.async_set_probe_target(1, 60)
            await session.controls.async_set_probe_target(1, 62)
            await session.controls.async_clear_probe_target(1)
        assert kinds(hub) == [4, 1, 1, 4, 1, 1]
        assert session.controls.confirmed_changes == 4
        assert hub.timers[0][0] == ACTIVE

    simulate(hub, scenario, known=True)


@pytest.mark.parametrize("operation", ["set", "clear", "replace", "after removal"])
@pytest.mark.parametrize("progress", [False, True])
def test_a_warming_probe_during_the_send_reservation(operation, progress):
    hub = SimulatedHub()

    async def scenario(session):
        controls = session.controls
        probe = hub.probes[0]
        if operation != "set":
            await controls.async_set_probe_target(0, 60)
        if progress:
            probe["extra"] = probe_times(0, 950)
        reserve = session.async_reserve_command
        updates = []

        def warm():
            updates.append(kinds(hub))
            probe["temperature"] += 1
            if progress and probe["state"] == ACTIVE:
                probe["extra"] = probe_times(600000, 1050)
            hub.report()

        async def wait():
            if not updates and (operation != "after removal" or probe["state"] == PROBED):
                asyncio.get_running_loop().call_later(1, warm)
                await asyncio.sleep(2)
            await reserve()

        with patch.object(session, "async_reserve_command", wait):
            if operation == "clear":
                await controls.async_clear_probe_target(0)
            else:
                await controls.async_set_probe_target(0, 71.1)
        before = [] if operation == "set" else [4, 1]
        assert updates == [before + ([1] if operation == "after removal" else [])]
        assert (
            kinds(hub)
            == {
                "set": [4, 1],
                "clear": [4, 1, 1],
                "replace": [4, 1, 1, 4, 1],
                "after removal": [4, 1, 1, 4, 1],
            }[operation]
        )
        assert controls.confirmed_changes == {"set": 1, "clear": 2}.get(operation, 3)

    simulate(hub, scenario, known=True)


@pytest.mark.parametrize("state", [READY, COMPLETE, ACTIVE])
@pytest.mark.parametrize(
    "fault", ["none", "missing", "sentinel", "guided", "identity", "same tick"]
)
def test_only_a_reading_on_the_same_manual_probe_can_change_during_clear(state, fault):
    hub = SimulatedHub()
    probe = hub.probes[0]
    probe.update(state=state, plan=1)
    if fault == "guided":
        probe["program"] = GUIDED
    report = hub.report

    def burst():
        hub.report = report
        report()
        probe["temperature"] -= 1
        if fault == "missing":
            probe["temperature"] = None
        elif fault == "sentinel":
            probe["temperature"] = 32768
        elif fault == "identity":
            probe["extra"] = tlv(20, b"another")
        if fault == "same tick":
            report_on_same_tick(hub, report)
        else:
            report()

    async def scenario(session):
        hub.report = burst
        change = session.controls.async_clear_probe_target(0)
        if fault == "none":
            await change
            assert kinds(hub) == [1]
        else:
            await refused(change, "report_unclear")
            assert not hub.commands

    simulate(hub, scenario, known=True)


@pytest.mark.parametrize(
    "fault", ["at target", "reached then cooled", "disconnected", "plan", "state", "same tick"]
)
@pytest.mark.parametrize("advancing_elapsed", [False, True])
def test_a_conflict_after_removal_cannot_start_a_new_target(fault, advancing_elapsed):
    hub = SimulatedHub()
    probe = hub.probes[0]
    probe.update(state=ACTIVE, plan=1)
    if advancing_elapsed:
        probe["extra"] = probe_times(0, 950)

    async def scenario(session):
        reserve = session.async_reserve_command

        async def wait():
            if probe["state"] == PROBED:
                if advancing_elapsed:
                    probe["extra"] = probe_times(0, 1050)
                if fault == "plan":
                    probe["plan"] += 1
                elif fault == "state":
                    probe["state"] = READY
                elif fault == "same tick":
                    probe["temperature"] += 1
                else:
                    probe["temperature"] = None if fault == "disconnected" else 711
                if fault == "same tick":
                    report_on_same_tick(hub, hub.report)
                else:
                    hub.report()
                if fault == "reached then cooled":
                    probe["temperature"] = 710
                    hub.report()
                await asyncio.sleep(1)
            await reserve()

        with patch.object(session, "async_reserve_command", wait):
            await refused(session.controls.async_set_probe_target(0, 71.1), "target_not_replaced")
        assert session.controls.last_replacement_check_error == "report_unclear"
        assert kinds(hub) == [1]
        assert session.controls.confirmed_changes == 1

    simulate(hub, scenario, known=True)


@pytest.mark.parametrize("previous_check", [False, True])
def test_a_background_capability_reply_cannot_start_a_drain(previous_check):
    hub = SimulatedHub()

    async def scenario(session):
        if previous_check:
            assert await session.async_takes_requests()
            await asyncio.sleep(11)
            session._pacing.congested = True
        hub.ignored = {0x0E}
        await session._async_send(0x0E)
        async with session.controls._change_slot(), session.extra_status_reads():
            await asyncio.sleep(1)
            hub.push(0x88, hub.capabilities)
            await asyncio.sleep(0.1)
            assert 0x0E not in session._unanswered
            assert not session._pacing.draining
            assert session._pacing.interval == socket.STATUS_INTERVAL
            count = hub.reads.count(0x05)
            if previous_check:
                # Preserve the existing slow turn, without adding a drain.
                await asyncio.sleep(9)
            await session.async_request_cook_report()
            assert hub.reads.count(0x05) == count + 1
        session._forget_questions()
        assert session._first_asked_at == -math.inf

    simulate(hub, scenario, known=previous_check)


@pytest.mark.parametrize("fault", ["temperature", "plan", "removed", "restore"])
def test_a_conflict_at_the_selected_probe_still_vetoes_the_change(fault):
    hub = SimulatedHub()
    report = hub.report

    def two_reports():
        report()
        if fault == "plan":
            hub.probes[0]["plan"] = 7
        elif fault == "removed":
            hub.probes.pop(0)
        else:
            hub.probes[0]["temperature"] = 701
        report()
        if fault == "restore":
            hub.probes[0]["temperature"] = 250
            report()

    async def scenario(session):
        with patch.object(hub, "report", two_reports):
            await refused(session.controls.async_set_probe_target(0, 60), "report_unclear")
        assert not hub.commands

    simulate(hub, scenario, known=True)


@pytest.mark.parametrize(
    ("remaining", "elapsed", "allowed"),
    [(299000, 1000, True), (299000, 1900, True), (300000, 0, False), (210000, 1500, False)],
)
def test_a_running_timer_can_tick_while_cancel_reads_it(remaining, elapsed, allowed):
    hub = SimulatedHub()
    hub.timers[0] = (ACTIVE, 299500, 500)
    report = hub.report

    def two_reports():
        report()
        if hub.timers[0][0] == ACTIVE:
            hub.timers[0] = (ACTIVE, remaining, elapsed)
        report()

    async def scenario(session):
        with patch.object(hub, "report", two_reports):
            change = session.controls.async_cancel_timer(0)
            if allowed:
                await change
                assert kinds(hub) == [2] and hub.timers[0][0] == IDLE
            else:
                await refused(change, "report_unclear")
                assert not hub.commands

    simulate(hub, scenario, known=True)


@pytest.mark.parametrize("fault", ["id", "elapsed", "missing", "drift", "boot"])
def test_a_different_or_uncertain_countdown_is_never_cancelled(fault):
    hub = SimulatedHub()
    hub.timers[0] = (ACTIVE, 291000, 9000)

    async def scenario(session):
        receive = session.controls.receive_report
        count = 0

        def change_timer(data, **kwargs):
            nonlocal count
            count += 1
            timer = data["timers"][0]
            if fault == "drift":
                # Each pair differs by only one second, but the total loses two.
                timer["time_remaining_s"] -= count - 1
            elif count == 2:
                if fault == "id":
                    timer["timer_id"] = 2
                elif fault == "elapsed":
                    timer["time_elapsed_s"] -= 1
                elif fault == "missing":
                    timer["time_remaining_s"] = None
                else:
                    # Exercise this layer separately from socket session invalidation.
                    data["boot_count"] += 1
            receive(data, **kwargs)

        with (
            repeat_report(hub, 3),
            patch.object(session.controls, "receive_report", change_timer),
        ):
            await refused(session.controls.async_cancel_timer(0), "report_unclear")
        assert not hub.commands

    simulate(hub, scenario, known=True)


def wireless_readings(changed=(), *, fault=None):
    identity = tlv(19, b"\x01" if fault == "wired" else b"\x02")
    identity += tlv(20, b"new" if changed and fault == "serial" else b"original")
    readings = [
        (tag, (value + (tag in changed)).to_bytes(2, "little"))
        for tag, value in [(23, 251), (23, 252), (24, 305), (25, 905)]
    ]
    if changed:
        if fault == "fewer segments":
            readings.pop(0)
        elif fault == "missing":
            readings.pop()
        elif fault == "sentinel":
            readings[1] = (23, b"\x00\x80")
        elif fault == "malformed":
            readings[-1] = (25, bytes(3))
    if fault == "duplicate":
        readings.append((24, b"\x34\x01"))
    return identity + b"".join(tlv(tag, raw) for tag, raw in readings)


@pytest.mark.parametrize("after_removal", [False, True])
@pytest.mark.parametrize("changed", [(22,), (23,), (24,), (25,), (23, 24, 25), (22, 23, 24, 25)])
@pytest.mark.parametrize("spare", [b"", tlv(23, b"\x00\x80")])
def test_wireless_readings_can_move_during_a_replacement(after_removal, changed, spare):
    hub = SimulatedHub()
    probe = hub.probes[0]
    battery = tlv(22, b"\x01") if 22 in changed else b""
    updated = tlv(22, b"\x00" if changed == (22,) else b"\x64") if battery else b""
    probe["extra"] = wireless_readings() + spare + battery

    async def scenario(session):
        controls = session.controls
        await controls.async_set_probe_target(0, 60)
        reserve = session.async_reserve_command
        updates = []

        async def wait():
            if not updates and probe["state"] == (PROBED if after_removal else ACTIVE):
                updates.append(kinds(hub))
                probe["extra"] = wireless_readings(changed) + spare + updated
                hub.report()
                await asyncio.sleep(1)
            await reserve()

        with patch.object(session, "async_reserve_command", wait):
            await controls.async_set_probe_target(0, 71.1)
        assert updates == [[4, 1, 1] if after_removal else [4, 1]]
        assert kinds(hub) == [4, 1, 1, 4, 1]
        assert controls.confirmed_changes == 3
        assert session._probe_targets.read_counts["matched"] == 2

    simulate(hub, scenario, known=True)


@pytest.mark.parametrize(
    "fault",
    ["serial", "fewer segments", "missing", "duplicate", "sentinel", "malformed", "wired", "clock"],
)
def test_auxiliary_temperatures_cannot_hide_a_probe_conflict(fault):
    assert_conflicting_probe_reports(
        wireless_readings(fault=fault),
        wireless_readings((23, 24, 25), fault=fault),
        same_tick=fault == "clock",
    )


@pytest.mark.parametrize(
    ("old", "new", "fault"),
    [
        (b"", tlv(22, b"\x32"), None),
        (tlv(22, b"\x32"), b"", None),
        (tlv(22, b"\x65"), tlv(22, b"\x64"), None),
        (tlv(22, b"\x32"), tlv(22, b"\xff"), None),
        (tlv(22, b"\x32"), tlv(22, b""), None),
        (tlv(22, b"\x32\x00"), tlv(22, b"\x31"), None),
        (tlv(22, b"\x32"), tlv(22, b"\x31") * 2, None),
        (tlv(22, b"\x32"), tlv(22, b"\x31"), "wired"),
        (tlv(22, b"\x32"), tlv(22, b"\x31"), "serial"),
        (tlv(22, b"\x32"), tlv(22, b"\x31"), "clock"),
    ],
)
def test_battery_update_must_be_valid_on_the_same_wireless_probe(old, new, fault):
    assert_conflicting_probe_reports(
        wireless_readings(fault=fault) + old,
        wireless_readings((22,), fault=fault) + new,
        same_tick=fault == "clock",
    )


def assert_conflicting_probe_reports(first, second, *, same_tick):
    hub = SimulatedHub()
    probe = hub.probes[0]
    probe["extra"] = first
    report = hub.report

    def burst():
        hub.report = report
        report()
        probe["extra"] = second
        if same_tick:
            report_on_same_tick(hub, report)
        else:
            report()

    async def scenario(session):
        hub.report = burst
        await refused(session.controls.async_set_probe_target(0, 60), "report_unclear")
        assert not hub.commands

    simulate(hub, scenario, known=True)


def probe_times(remaining, elapsed):
    return tlv(5, remaining.to_bytes(4, "little")) + tlv(6, elapsed.to_bytes(4, "little"))


@pytest.mark.parametrize("elapsed", [997, 1090])
def test_elapsed_time_on_a_free_probe_does_not_abort_a_replacement(elapsed):
    """Replay the action 29 burst. Only the elapsed time changes during the reservation."""
    hub = SimulatedHub()
    probe = hub.probes[0]
    probe["temperature"] = 247

    async def scenario(session):
        controls = session.controls
        await controls.async_set_probe_target(0, 61.7)
        probe.update(state=ACTIVE_FIXED, extra=probe_times(0, 1438))
        hub.report()
        await asyncio.sleep(0.65)
        loop = asyncio.get_running_loop()
        sent = []
        send = hub.send
        start = loop.time()

        async def paced(data):
            kind = socket.decode_routed_message(data).type_value
            sent.append(kind)
            # Supply the four cook reports and the settings push below.
            if len(sent) <= 5 and kind in READS:
                return
            await send(data)

        def removed():
            probe["extra"] = probe_times(0, 976)
            hub.report()

        def copy():
            report_on_same_tick(hub, hub.report)
            hub.push(0x83, tlv(4, hub.cloud) + tlv(17, hub.power))

        def progress():
            probe["extra"] = probe_times(0, elapsed)
            hub.report()

        # Timings approximate a sampled recording. The payloads are synthetic.
        loop.call_later(0.12, hub.push, 0x88, hub.capabilities)
        loop.call_later(0.66, hub.report)
        loop.call_later(1.25, removed)
        loop.call_later(1.26, copy)
        loop.call_later(1.37, progress)
        controls.last_replacement_check_error = "probe_missing"
        with patch.object(hub, "send", paced):
            await controls.async_set_probe_target(0, 72.8)
        assert controls.last_replacement_check_error is None
        assert sent[:6] == [0x0E, 0x05, 0x01, 0x05, 0x05, 0x04]
        assert loop.time() - start < 3
        assert kinds(hub) == [4, 1, 1, 4, 1]
        assert controls.confirmed_changes == 3
        assert session.program_read_counts["matched"] == 2

    simulate(hub, scenario, known=True)


@pytest.mark.parametrize(
    ("first", "second", "allowed"),
    [
        (probe_times(0, 975), probe_times(0, 985), True),
        (probe_times(0, 975), probe_times(0, 974), False),
        (probe_times(0, 975), b"", False),
        (b"", probe_times(0, 985), False),
        (probe_times(0, 975), probe_times(1, 985), False),
        (probe_times(1, 975), probe_times(1, 985), False),
        (probe_times(0, 975), tlv(5, bytes(4)) + tlv(6, bytes(3)), False),
        (probe_times(0, 975), probe_times(0, 985) + tlv(6, bytes(4)), False),
        (probe_times(0, 975), probe_times(0, 985) + tlv(9, bytes(4)), False),
        (probe_times(0, 975), probe_times(0, 985) + tlv(90, b"\x01"), False),
    ],
)
def test_free_probe_elapsed_time_requires_two_valid_reports_with_no_time_left(
    first, second, allowed
):
    hub = SimulatedHub()
    probe = hub.probes[0]
    report = hub.report

    def burst():
        hub.report = report
        probe["extra"] = first
        report()
        probe["extra"] = second
        probe["temperature"] += 1
        report()

    async def scenario(session):
        hub.report = burst
        change = session.controls.async_set_probe_target(0, 72.8)
        if allowed:
            await change
            assert kinds(hub) == [4, 1]
        else:
            await refused(change, "report_unclear")
            assert not hub.commands

    simulate(hub, scenario, known=True)


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (None, (600000, 1050)),  # The first report omits both time fields.
        ((0, 950), (600000, 1050)),  # First estimate arrives during the read.
        ((600000, 1000), (600000, 1100)),  # Only the wire milliseconds change.
        ((600000, 1950), (599900, 2050)),
        ((540000, 3000), (600000, 3000)),
    ],
)
@pytest.mark.parametrize("replace_target", [True, False])
def test_running_probe_progress_does_not_block_a_change(first, second, replace_target):
    hub = SimulatedHub()

    async def scenario(session):
        controls = session.controls
        await controls.async_set_probe_target(0, 60)
        probe = hub.probes[0]
        probe.update(state=ACTIVE_FIXED, extra=probe_times(*first) if first else b"")
        report = hub.report

        def burst():
            report()
            if probe["state"] == ACTIVE_FIXED:
                hub.uptime += 99
                probe["extra"] = probe_times(*second)
                report()

        with patch.object(hub, "report", burst):
            if replace_target:
                await controls.async_set_probe_target(0, 71.1)
                assert kinds(hub) == [4, 1, 1, 4, 1]
                assert session._probe_targets.read_counts["matched"] == 2
            else:
                await controls.async_clear_probe_target(0)
                assert kinds(hub) == [4, 1, 1]
                assert probe["state"] == PROBED
        assert controls.confirmed_changes == 2 + replace_target

    simulate(hub, scenario, known=True)


@pytest.mark.parametrize("operation", ["clear", "replace", "timer"])
@pytest.mark.parametrize("change", ["none", "progress", "same tick", "frozen", "range", "conflict"])
def test_target_readback_between_cook_reports_is_not_a_probe_change(operation, change):
    hub = SimulatedHub()
    probe = hub.probes[0]
    probe.update(state=ACTIVE_FIXED, plan=1)
    if change in ("progress", "conflict"):
        probe["extra"] = probe_times(0, 950)
    # The initial background program request is still in flight. Its
    # matching reply can fill in a single target or a range between pushes.
    triggers = [(3, 600)] if change != "range" else [(3, 600), (9, 400)]
    frame = program_frame(slot=0, plan=1, steps=[(2, triggers, 2)]).replace(PROGRAM_ID, ZERO)
    report = hub.report

    async def scenario(session):
        assert hub.reads.count(0x0B) == 1
        assert session._probe_targets.read_counts["matched"] == 0

        def burst():
            hub.report = report
            if change == "frozen":
                report_on_same_tick(hub, report, 6)
            else:
                report()
            hub.push(0x86, frame)
            if change in ("same tick", "frozen"):
                report_on_same_tick(hub, report)
                return
            if change in ("progress", "conflict"):
                probe["extra"] = probe_times(600000, 1050)
            if change == "conflict":
                if operation == "timer":
                    hub.timers[0] = (ACTIVE, 60000, 0)
                else:
                    probe["plan"] += 1
            report()

        hub.report = burst
        controls = session.controls
        if operation == "timer":
            action = controls.async_start_timer(0, 7)
        elif operation == "replace":
            action = controls.async_set_probe_target(0, 71.1)
        else:
            action = controls.async_clear_probe_target(0)
        if change in ("conflict", "frozen"):
            await refused(action, "report_unclear")
            assert not hub.commands
            assert session._probe_targets.read_counts["matched"] == 1
            return
        await action
        assert kinds(hub) == {"timer": [2], "clear": [1], "replace": [1, 4, 1]}[operation]
        assert session._probe_targets.read_counts["matched"] == 1 + (operation == "replace")
        assert controls.confirmed_changes == 1 + (operation == "replace")

    simulate(hub, scenario, known=True)


def test_new_value_for_an_already_known_target_still_stops_removal():
    hub = SimulatedHub()
    hub.probes[0].update(state=ACTIVE_FIXED, plan=1)

    def program(value):
        frame = program_frame(slot=0, plan=1, steps=[(2, [(3, value)], 2)])
        return frame.replace(PROGRAM_ID, ZERO)

    first = program(600)
    hub.plans[0] = (first[2:19], first[19:])

    async def scenario(session):
        assert session._probe_targets.read_counts["matched"] == 1
        hub.ignored = {0x0B}
        # Let the background recheck go out, then deliver it mid-read.
        await asyncio.sleep(70)
        assert hub.reads.count(0x0B) == 2
        report = hub.report

        def burst():
            report()
            hub.push(0x86, program(700))
            report()

        with patch.object(hub, "report", burst):
            await refused(session.controls.async_clear_probe_target(0), "report_unclear")
        assert session._probe_targets.read_counts["matched"] == 2
        assert not hub.commands

    simulate(hub, scenario, known=True)


@pytest.mark.parametrize(
    "fault",
    [
        "same tick",
        "backwards",
        "plan",
        "temperature missing",
        "temperature duplicated",
        "lost times",
        "temperature reached",
        "state",
        "unknown field",
        "session",
        "step",
        "program",
        "missing",
        "duplicate",
        "malformed",
        "prompt",
        "restored",
    ],
)
def test_a_progress_update_cannot_mask_a_probe_conflict(fault):
    hub = SimulatedHub()

    async def scenario(session):
        controls = session.controls
        await controls.async_set_probe_target(0, 60)
        probe = hub.probes[0]
        probe.update(state=ACTIVE_FIXED, extra=probe_times(0, 950))
        report = hub.report

        def burst():
            report()
            probe["extra"] = probe_times(600000, 1050)
            if fault == "same tick":
                report_on_same_tick(hub, report)
                return
            if fault == "backwards":
                probe["extra"] = probe_times(600000, 949)
            elif fault in ("plan", "restored"):
                probe["plan"] += 1
            elif fault == "temperature missing":
                probe["temperature"] = None
            elif fault == "temperature duplicated":
                probe["extra"] += tlv(10, b"\xfb\x00")
            elif fault == "lost times":
                probe["extra"] = b""
            elif fault == "temperature reached":
                probe["temperature"] = 711
            elif fault == "state":
                probe["state"] = ACTIVE
            elif fault == "unknown field":
                probe["extra"] += tlv(90, b"\x01")
            elif fault == "session":
                probe["extra"] += tlv(2, b"\x02")
            elif fault == "step":
                probe["extra"] += tlv(7, b"\x03")
            elif fault == "program":
                probe["program"] = GUIDED
            elif fault == "missing":
                probe["extra"] = tlv(5, bytes(4))
            elif fault == "duplicate":
                probe["extra"] += tlv(6, bytes(4))
            elif fault == "malformed":
                probe["extra"] = tlv(5, bytes(3)) + tlv(6, bytes(4))
            else:
                probe["extra"] += tlv(9, bytes(4))
            hub.uptime += 99
            report()
            if fault == "restored":
                probe["plan"] -= 1
                report()

        with patch.object(hub, "report", burst):
            await refused(controls.async_set_probe_target(0, 71.1), "report_unclear")
        assert kinds(hub) == [4, 1]

    simulate(hub, scenario, known=True)


def test_matching_reports_through_a_probe_replacement_need_no_retry():
    hub = SimulatedHub()

    async def scenario(session):
        await session.controls.async_set_probe_target(0, 60)
        with repeat_report(hub, 3):
            await session.controls.async_set_probe_target(0, 70)
        assert kinds(hub) == [0x04, 0x01, 0x01, 0x04, 0x01]
        assert session.controls.confirmed_changes == 3

    simulate(hub, scenario, known=True)


@pytest.mark.parametrize(("probe", "copies"), [(True, 1), (True, 2), (False, 1)])
def test_identical_copies_of_a_fresh_report_do_not_veto_a_slot_read(probe, copies):
    hub = SimulatedHub()

    async def scenario(session):
        with repeat_report(hub, 1 + copies, same_tick=True):
            if probe:
                # A real 181 °F request was refused after two equal-clock reports.
                await session.controls.async_set_probe_target(0, 82.8)
                await session.controls.async_set_probe_target(0, 85)
                await session.controls.async_clear_probe_target(0)
                assert kinds(hub) == [4, 1, 1, 4, 1, 1]
                assert session.controls.confirmed_changes == 4
            else:
                await session.controls.async_start_timer(0, 7)
                await session.controls.async_cancel_timer(0)
                assert kinds(hub) == [2, 2]
                assert session.controls.confirmed_changes == 2

    simulate(hub, scenario, known=True)


@pytest.mark.parametrize("fault", ["frozen", "other slot", "selected slot", "reverted"])
def test_equal_ticks_cannot_supply_freshness_or_hide_a_conflict(fault):
    hub = SimulatedHub()
    report = hub.report

    def burst():
        if fault == "frozen":
            report_on_same_tick(hub, report, 6)
        else:
            report()
            if fault == "other slot":
                hub.timers[1] = (ACTIVE, 90000, 0)
            else:
                hub.probes[0]["temperature"] += 1
        report_on_same_tick(hub, report)
        if fault == "reverted":
            hub.probes[0]["temperature"] -= 1
            report_on_same_tick(hub, report, 9)

    async def scenario(session):
        with patch.object(hub, "report", burst):
            await refused(session.controls.async_set_probe_target(0, 82.8), "report_unclear")
        assert not hub.commands

    simulate(hub, scenario, known=True)


@pytest.mark.parametrize("conflict", ["changed", "restored", "late", "reboot", "same tick"])
def test_conflicting_or_unordered_reports_cannot_authorize_a_change(conflict):
    hub = SimulatedHub()

    async def scenario(session):
        report = hub.report

        def conflict_during_read():
            report()
            if conflict in ("changed", "restored"):
                hub.timers[0] = (ACTIVE, 90000, 0)
            elif conflict == "late":
                hub.uptime -= 2
            elif conflict == "reboot":
                hub.boot += 1
            else:
                hub.timers[0] = (ACTIVE, 90000, 0)
                report_on_same_tick(hub, report)
                return
            report()
            if conflict in ("restored", "late"):
                hub.timers.clear()
                hub.uptime += 2
                report()

        with patch.object(hub, "report", conflict_during_read):
            reason = "not_connected" if conflict == "reboot" else "report_unclear"
            await refused(session.controls.async_start_timer(0, 5), reason)
        assert not hub.commands

    simulate(hub, scenario, known=True)


@pytest.mark.parametrize("invalid", [1, 2])
@pytest.mark.parametrize("same_tick", [False, True])
def test_a_readings_only_report_breaks_a_run_of_matching_reports(invalid, same_tick):
    hub = SimulatedHub()

    async def scenario(session):
        receive = session.controls.receive_report
        count = 0

        def receive_one_for_readings_only(data, *, received_at, readings_only):
            nonlocal count
            count += 1
            receive(data, received_at=received_at, readings_only=readings_only or count == invalid)

        with (
            repeat_report(hub, 3, same_tick=same_tick),
            patch.object(session.controls, "receive_report", receive_one_for_readings_only),
        ):
            await refused(session.controls.async_start_timer(0, 5), "report_unclear")
        assert not hub.commands

    simulate(hub, scenario, known=True)


@pytest.mark.parametrize("same_tick", [True, False])
def test_a_matching_report_after_the_timer_decision_still_vetoes_the_write(same_tick):
    hub = SimulatedHub()

    async def scenario(session):
        send = session.async_send_cook_command

        async def report_before_write(command):
            if same_tick:
                report_on_same_tick(hub, hub.report)
            else:
                hub.report()
            await asyncio.sleep(0.01)
            await send(command)

        with patch.object(session, "async_send_cook_command", report_before_write):
            await refused(session.controls.async_start_timer(0, 5), "not_connected")
        assert not hub.commands
        assert session.controls.unsent_changes == 1

    simulate(hub, scenario, known=True)


class HoldingHub(SimulatedHub):
    """Model one possible cause of the recorded bursts, a fixed queue ahead of us."""

    def __init__(self, behind: int, *, version: int = 10) -> None:
        super().__init__(version)
        self.behind = behind
        self.delay = 0.2
        self.held: list[bytes] = []

    async def send(self, data: bytes) -> None:
        self.held.append(data)
        if len(self.held) > self.behind:
            asyncio.get_running_loop().call_later(self.delay, self.process, self.held.pop(0))

    def apply(self, kind: int, payload: bytes) -> None:
        super().apply(kind, payload)
        self.report()  # A real Hub reports a change without being asked.


def test_three_reports_then_three_answers_match_the_b11_burst():
    hub = HoldingHub(3)

    async def send(*kinds):
        for kind in kinds:
            await hub.send(socket.encode_routed_message(DEVICE_ID, APPLIANCE_ID, 1, kind, b""))
        await asyncio.sleep(1)
        frames = [hub.frames.get_nowait() for _ in range(hub.frames.qsize())]
        return [socket.decode_routed_message(frame).type_value for frame in frames]

    async def main():
        assert await send(0x05, 0x05, 0x05) == []
        for _question in range(3):
            assert await send(0x0E) == [0x80]
        assert await send(0x05, 0x05, 0x05) == [0x88, 0x88, 0x88]

    with asyncio.Runner(loop_factory=_VirtualLoop) as runner:
        runner.run(main())


@pytest.mark.parametrize("clear", [False, True])
def test_b11_probe_change_behind_three_messages_is_not_refused(clear):
    # Three lone questions at 0, 10 and 20 seconds each got a cook report. The
    # capability answers arrived together after the 25-second check had failed.
    hub = HoldingHub(3)

    async def scenario(session):
        await asyncio.sleep(65)
        read = socket.encode_routed_message(DEVICE_ID, APPLIANCE_ID, 1, 0x05, b"")
        hub.held = [read] * 3
        # Each reply comes a little sooner, so no routine read falls due in between.
        for after, delay in ((5, 0.15), (15, 0.1)):
            asyncio.get_running_loop().call_later(after, setattr, hub, "delay", delay)
        if clear:
            hub.probes[0].update(state=ACTIVE, plan=3)
            await session.controls.async_clear_probe_target(0)
            assert kinds(hub) == [0x01]
        else:
            await session.controls.async_set_probe_target(0, 60)
            assert kinds(hub) == [0x04, 0x01]
        assert session.controls.confirmed_changes == 1

    simulate(hub, scenario, known=True)


@pytest.mark.parametrize(
    ("behind", "pushes"), [(4, True), (5, True), (3, False), (4, False), (5, False), (None, True)]
)
def test_a_delayed_settings_report_does_not_strand_the_first_timer_check(behind, pushes):
    # A settings report took a second. Then three questions and no other
    # reads went out before the deadline. Model both a fixed late answer
    # and one held behind several messages for the entire operation.
    hub = HoldingHub(0)

    async def scenario(session):
        loop = asyncio.get_running_loop()
        hub.delay = 1
        await session.async_request_settings_report()
        await asyncio.sleep(1.4)
        hub.delay = 0.1
        await session.async_request_cook_report()
        await asyncio.sleep(3.2)
        assert session._answer_delays[-1] == 1

        original = hub.send
        start = loop.time()
        sent = []
        answers = []
        push = hub.push

        def record(kind, *args, **kwargs):
            if kind == 0x88:
                answers.append(loop.time() - start)
            push(kind, *args, **kwargs)

        hub.push = record
        hub.behind = behind or 0
        poll = socket.encode_routed_message(DEVICE_ID, APPLIANCE_ID, 1, 0x05, b"")
        hub.held = [poll] * hub.behind

        async def send(data):
            kind = socket.decode_routed_message(data).type_value
            sent.append((loop.time() - start, kind))
            if kind not in READS:
                assert answers
            if behind is None:
                if len(sent) == 1:
                    loop.call_later(30.3, hub.process, data)
                elif kind == 0x0E:
                    loop.call_later(0.08, hub.report)
                return
            if len(sent) == 1:
                # The first question got no prompt response.
                hub.held.pop(0)
                hub.held.append(data)
                return
            await original(data)

        hub.send = send
        loop.call_later(7.1, hub.push, 0x83, tlv(17, hub.power))
        loop.call_later(7.16, hub.report)
        if pushes:
            loop.call_later(20.08, hub.push, 0x83, tlv(17, hub.power))
            loop.call_later(17.16, hub.report)
            loop.call_later(27.16, hub.report)
        if behind is None:
            await refused(session.controls.async_start_timer(0, 7), "not_taking_requests")
            assert loop.time() - start == 25 and not answers
            await asyncio.sleep(6)
            assert answers and not hub.commands
            return

        await session.controls.async_start_timer(0, 7)
        assert 0 < answers[0] < 25
        await session.controls.async_cancel_timer(0)
        assert session.controls.confirmed_changes == 2
        assert kinds(hub) == [2, 2]

    simulate(hub, scenario, known=True)


@pytest.mark.parametrize(
    ("release", "prompt"), [(4, False), (5, False), (5, True), (6, True), (None, False)]
)
@pytest.mark.parametrize("established", [False, True])
def test_timer_cancel_after_a_poll_crosses_the_retry(release, prompt, established):
    # A previous check took three questions. The next one had no speed
    # estimate. Two quick reads left the second unanswered at the retry.
    # The first capability report came after the check, following two more
    # sends. Keep that fixed delay separate from a send-dependent release.
    hub = SimulatedHub()
    hub.timers[0] = (ACTIVE, 420000, 0)

    async def scenario(session):
        if established:
            await asyncio.sleep(12)  # Include an answered poll after subscription.
        loop = asyncio.get_running_loop()
        start = loop.time()
        sent = []
        answers = []

        def answer():
            answers.append(loop.time() - start)
            hub.push(0x88, hub.capabilities)

        async def send(data):
            kind = socket.decode_routed_message(data).type_value
            if answers:
                loop.call_later(0.1, hub.process, data)
                return
            assert kind in READS
            sent.append((loop.time() - start, kind))
            if len(sent) == release:
                loop.call_later(0.11, answer)
            elif prompt and len(sent) >= 4:
                loop.call_later(0.11, hub.report)

        hub.send = send
        for after in (0.09, 5.92, 10.12, 20.17):
            loop.call_later(after, hub.report)
        if release is None:
            loop.call_later(30.45, answer)

        # Without post-subscription evidence, five or six writes could overrun
        # a slow receiver which is still working on the first question.
        if not established and prompt:
            await refused(session.controls.async_cancel_timer(0), "not_taking_requests")
            assert not hub.commands and len(sent) <= 4
            assert loop.time() - start == 25
            return
        if release is not None:
            await session.controls.async_cancel_timer(0)
            assert len(answers) == 1 and answers[0] < 25
            assert kinds(hub) == [2] and hub.timers[0][0] == IDLE
        else:
            await refused(session.controls.async_cancel_timer(0), "not_taking_requests")
            assert loop.time() - start == 25 and not answers
            await asyncio.sleep(6)
            if release is None:
                assert answers == pytest.approx([30.45])
            assert not hub.commands and hub.timers[0][0] == ACTIVE

    simulate(hub, scenario, known=True)


@pytest.mark.parametrize("answer_retry", [True, False])
@pytest.mark.parametrize("pushes", [(), (0.09,), (0.09, 0.4)])
def test_idle_cook_polls_keep_a_responsive_hub_connected_after_a_retry(answer_retry, pushes):
    hub = SimulatedHub()

    async def scenario(session):
        loop = asyncio.get_running_loop()
        questions = 0
        recovering = False
        cook_reads = 0

        async def send(data):
            nonlocal questions, cook_reads
            kind = socket.decode_routed_message(data).type_value
            delay = 0.1
            if kind == 0x0E and not recovering:
                questions += 1
                if questions == 1 or not answer_retry:
                    return
                delay = 2
            if kind == 0x05 and recovering:
                cook_reads += 1
                if pushes and cook_reads % 2 == 0:
                    delay = 4.8
            loop.call_later(delay, hub.process, data)

        hub.send = send
        # An early burst during the check does not mean more reports will follow.
        for offset in pushes:
            loop.call_later(offset, hub.report)
        if answer_retry:
            await session.controls.async_start_timer(0, 7)
        else:
            await refused(session.controls.async_start_timer(0, 7), "not_taking_requests")
        assert questions >= 2
        recovering = True
        timeouts = list(session.receive_timeouts)
        if pushes:
            await asyncio.sleep(60)
            assert 4 <= cook_reads <= 6
            assert session.receive_timeouts == timeouts
        else:
            # Previously the next poll went out after 20 seconds. A change
            # between the silence deadline and that poll failed as disconnected.
            await asyncio.sleep(16.5)
            assert session.cook_commands_ready
            assert session.receive_timeouts == timeouts
            if answer_retry:
                await session.controls.async_cancel_timer(0)
            else:
                await session.controls.async_start_timer(0, 7)
            assert kinds(hub) == ([2, 2] if answer_retry else [2])

    simulate(hub, scenario, known=True)


async def clear_after_three_questions(hub, session):
    """Reproduce the successful change immediately before the b12 refusal."""

    send = hub.send
    questions = []

    async def hold_questions(data):
        if socket.decode_routed_message(data).type_value != 0x0E:
            await send(data)
            return
        questions.append(data)
        if len(questions) == 3:
            loop = asyncio.get_running_loop()
            for index, question in enumerate(questions):
                loop.call_later(0.1 * (index + 1), hub.process, question)

    hub.send = hold_questions
    await session.controls.async_clear_probe_target(0)
    await asyncio.sleep(0.4)
    hub.send = send
    assert len(questions) == 3 and kinds(hub) == [0x01]


@pytest.mark.parametrize("behind", [3, 4, 5])
@pytest.mark.parametrize("first_push", [9.97, 3.5])
def test_a_retried_check_does_not_strand_the_next_probe_target(behind, first_push):
    # The real Hub sent cook reports during a check but no capability report
    # until after the deadline. Model older reports released by later reads.
    hub = HoldingHub(0)
    hub.probes[0].update(state=ACTIVE, plan=3)

    async def scenario(session):
        await clear_after_three_questions(hub, session)
        read = socket.encode_routed_message(DEVICE_ID, APPLIANCE_ID, 1, 0x05, b"")
        hub.behind = behind
        hub.held = [read] * behind
        loop = asyncio.get_running_loop()
        # Cover a routine push near a retry and another between paced reads.
        for offset in (0, 10, 20):
            loop.call_later(first_push + offset, hub.report)
        start = loop.time()
        await session.controls.async_set_probe_target(0, 82.8)
        assert session.controls.confirmed_changes == 2
        assert kinds(hub) == [0x01, 0x04, 0x01]
        assert loop.time() - start < 25

    simulate(hub, scenario, known=True)


def test_delayed_first_report_still_allows_settings_after_version_negotiation():
    # With no replies after five sends, the next version trial uses one
    # slow turn. Silence still counts at 15 and 30 seconds. Neither
    # version gets to send a second subscription burst.
    hub = HoldingHub(5, version=11)
    hub.capabilities = capabilities()

    async def scenario(session):
        await asyncio.sleep(60)
        assert session._reporting_since == pytest.approx(41.45)
        await session.controls.async_set_display_name("Patio")
        assert kinds(hub) == [9]
        assert session.controls.confirmed_changes == 1

    simulate(hub, scenario, known=True, errors=[SILENCE_ERROR] * 2, **GRILL)


@pytest.mark.parametrize("behind", range(6))
def test_a_hub_that_holds_messages_confirms_every_change(behind):
    hub = HoldingHub(behind)

    async def scenario(session):
        controls = session.controls
        await asyncio.sleep(60)
        # With the subscription and a retry still outstanding, leave one
        # burst of send spacing before a fifth read. If even that gets
        # no answer, use one slow turn. Only startup shifts.
        assert session._reporting_since == pytest.approx(
            (0.5, 0.5, 0.7, 10.7, 21.45, 41.45)[behind]
        )
        loop = asyncio.get_running_loop()
        check = session.async_takes_requests
        checks = []

        async def timed_check():
            started = loop.time()
            answer = await check()
            checks.append(loop.time() - started)
            return answer

        session.async_takes_requests = timed_check
        for change in (
            partial(controls.async_start_timer, 0, 5),
            partial(controls.async_cancel_timer, 0),
            partial(controls.async_set_display_name, "Patio"),
            partial(controls.async_set_probe_target, 0, 60),
            partial(controls.async_set_probe_target, 0, 70),
            partial(controls.async_clear_probe_target, 0),
        ):
            started = loop.time()
            await change()
            # A replacement also waits for removal, storage, start and readback.
            assert loop.time() - started < (25 if behind <= 3 else 30)
            await asyncio.sleep(1)
        assert len(checks) == 6 and max(checks) < 10
        assert (controls.unconfirmed_changes, controls.unsent_changes) == (0, 0)

    simulate(hub, scenario, known=True, errors=[SILENCE_ERROR] * max(0, behind - 3))


@pytest.mark.parametrize("history", ["none", "startup", "established"])
@pytest.mark.parametrize("reply", ["prompt", "late", "other", "malformed"])
def test_extra_reads_are_bounded_and_never_authorize_a_command(reply, history):
    hub = SimulatedHub()

    async def scenario(session):
        if history == "established":
            await asyncio.sleep(10)
        loop = asyncio.get_running_loop()
        start = loop.time()
        sent = []

        async def send(data):
            sent.append((loop.time() - start, socket.decode_routed_message(data).type_value))
            if reply == "other":
                loop.call_later(0.2, hub.push, 0x99)
            elif reply == "malformed":
                loop.call_later(0.2, hub.push, 0x80, b"\xff")
            else:
                loop.call_later(0.5 if reply == "prompt" else 0.51, hub.report)

        hub.send = send
        if history == "none":
            session._answer_delays.clear()
        # Keep the regular ten-second late-report poll out of the measurement.
        for after in (8.75, 17.75):
            loop.call_later(after, hub.report)
        await refused(session.controls.async_start_timer(0, 5), "not_taking_requests")
        assert loop.time() - start == 25
        assert [at for at, kind in sent if kind == 0x0E] == [0, 10, 20]
        assert {kind for _, kind in sent} <= {0x05, 0x0E}
        # Without an answer to judge by, only the ordinary questions go out.
        times = (
            {"none": [], "startup": [5], "established": [5, 6, 7, 8, 9]}[history]
            if reply == "prompt"
            else []
        )
        assert [at for at, kind in sent if kind == 0x05] == times

    simulate(hub, scenario, known=True)


def test_cancelling_a_change_disarms_the_scheduled_read():
    hub = SimulatedHub()

    async def scenario(session):
        hub.ignored = {0x0E}
        before = hub.reads.count(0x05)
        change = asyncio.create_task(session.controls.async_start_timer(0, 5))
        await asyncio.sleep(0.2)
        hub.report()
        await asyncio.sleep(0.2)
        change.cancel()
        with pytest.raises(asyncio.CancelledError):
            await change
        await asyncio.sleep(6)
        assert hub.reads.count(0x05) == before
        assert not hub.commands

    simulate(hub, scenario, known=True)


def test_a_late_report_that_the_old_target_is_gone_does_not_lose_the_new_one():
    hub = SimulatedHub()

    async def scenario(session):
        controls = session.controls
        await controls.async_set_probe_target(0, 60)
        original = hub.report

        def late() -> None:
            asyncio.get_running_loop().call_later(16, original)

        def removes(kind, payload):
            SimulatedHub.apply(hub, kind, payload)
            # Only the report after the removal is late.
            hub.report = late if kind == 0x01 and hub.probes[0]["state"] == PROBED else original

        hub.apply = removes
        await controls.async_set_probe_target(0, 70)
        assert hub.probes[0]["state"] == ACTIVE
        assert len(session.receive_timeouts) == 1
        assert (controls.confirmed_changes, controls.unconfirmed_changes) == (3, 0)

    simulate(hub, scenario)


@pytest.mark.parametrize("fault", ["ignored", "refused"])
def test_a_target_is_kept_when_its_slot_can_no_longer_be_read(fault):
    hub = SimulatedHub()

    async def scenario(session):
        controls = session.controls
        await controls.async_set_probe_target(0, 60)
        setattr(hub, fault, {0x0B})
        await asyncio.sleep(105)  # Past the next look at the target.
        assert session.target_unreadable(0) and not session.target_unreadable(1)
        sent = len(hub.commands)
        await refused(controls.async_set_probe_target(0, 70), "target_unreadable")
        assert len(hub.commands) == sent
        setattr(hub, fault, set())
        await asyncio.sleep(120)
        await controls.async_set_probe_target(0, 70)
        assert session.socket_connections == 1

    simulate(hub, scenario)


@pytest.mark.parametrize("fault", ["ignored", "refused"])
def test_a_probe_that_cannot_be_read_does_not_stop_a_change_to_another(fault):
    hub = SimulatedHub()
    hub.probes[1] = {"state": ACTIVE, "temperature": 250, "program": ZERO, "plan": 1}
    faulty = {"ignored": None, "refused": 0x87}[fault]
    answer = hub.send

    async def send(data):
        message = socket.decode_routed_message(data)
        if (message.type_value, message.payload) == (0x0B, b"\x01\x01"):
            if faulty is not None:
                # A slow refusal can arrive after the next command.
                asyncio.get_running_loop().call_later(2, hub.push, faulty, b"\x00\x01\x01")
            return
        await answer(data)

    hub.send = send

    async def scenario(session):
        # Start the changes at different points of the other probe's reads.
        for number in range(60):
            await session.controls.async_set_probe_target(0, 60 + number % 2)
            await asyncio.sleep(7)
        assert session.target_unreadable(1) and not session.target_unreadable(0)
        assert session.socket_connections == 1

    simulate(hub, scenario)


def test_a_late_report_does_not_hide_refusal_of_the_current_target_read():
    hub = SimulatedHub()
    hub.refused = {0x0B}
    answer = hub.send
    read_at = []

    async def send(data):
        if socket.decode_routed_message(data).type_value == 0x0B:
            read_at.append(asyncio.get_running_loop().time())
            # Invalidate the running report between the read and its refusal.
            hub.uptime -= 2
            hub.report()
        await answer(data)

    hub.send = send

    async def scenario(session):
        await refused(session.controls.async_set_probe_target(0, 60), "not_confirmed")
        assert session.target_unreadable(0)
        assert len(read_at) == 1
        assert asyncio.get_running_loop().time() - read_at[0] < 1

    simulate(hub, scenario, known=True)


def test_a_hub_that_refuses_target_reads_is_found_out():
    hub = SimulatedHub()
    hub.refused = {0x0B}

    async def scenario(session):
        controls = session.controls
        await refused(controls.async_set_probe_target(0, 60), "not_confirmed")
        await asyncio.sleep(3600)
        sent = len(hub.commands)
        await refused(controls.async_set_probe_target(0, 70), "target_unreadable")
        assert len(hub.commands) == sent
        assert hub.reads.count(0x0B) < 20
        assert session.socket_connections == 1

    # A refused target read never costs the connection.
    simulate(hub, scenario)


COMMANDS = (
    StartTimer(0, 5),
    SetDisplayContent(1),
    ToggleLight(),
    SetGrillTemperature(1500),
    SetBurners((BurnerSetting(0, True, 141, False),), chosen_index=0, chosen_level=6),
    ShutDown(),
)


def simulated_grill(version=11, *, mode=GRILL_MODE):
    """A made-up grill that is cooking. None of this was seen on a real one."""

    hub = SimulatedHub(version)
    hub.capabilities = capabilities()
    hub.mode = mode
    hub.grill_target = 1200 if mode == GRILL_MODE else None
    hub.burners = [burner(0), burner(1, kind=SEAR), burner(2, state=1, flame=0, intensity=0)]
    return hub


def test_read_only_sends_nothing_whatever_the_device_supports():
    hub = simulated_grill()

    async def scenario(session):
        controls = session.controls
        assert WeberOptions().control_access is ControlAccess.READ_ONLY
        controls.prepare_shutdown()
        controls.prepare_burner_level(0, 6)
        for change, reason in (
            (controls.async_start_timer(0, 5), "controls_off"),
            (controls.async_cancel_timer(0), "controls_off"),
            (controls.async_set_probe_target(0, 60), "controls_off"),
            (controls.async_clear_probe_target(0), "controls_off"),
            (controls.async_set_display_name("Patio"), "controls_off"),
            (controls.async_set_temperature_unit("fahrenheit"), "controls_off"),
            (controls.async_set_display_content("both"), "controls_off"),
            (controls.async_toggle_light(), "controls_off"),
            (change_grill(session, 150), "grill_temperature_not_supported"),
            (controls.async_confirm_burner_level(), "burner_not_supported"),
            (controls.async_shut_down(), "shutdown_not_supported"),
        ):
            await refused(change, reason)
        for command in COMMANDS:
            with pytest.raises(CommandNotSentError, match="not allowed"):
                await session.async_send_cook_command(command)

    simulate(hub, scenario, access=ControlAccess.READ_ONLY, override=True)
    assert hub.commands == []


@pytest.mark.parametrize("access", list(ControlAccess))
@pytest.mark.parametrize("override", [False, True])
def test_a_connect_hub_can_never_be_sent_a_grill_command(access, override):
    """No choice in the settings gives a Hub anything it did not report."""

    hub = SimulatedHub(11)

    async def scenario(session):
        controls = session.controls
        controls.prepare_shutdown()
        controls.prepare_burner_level(0, 0)
        for change in (
            controls.async_toggle_light(),
            change_grill(session, 150),
            controls.async_confirm_burner_level(),
            controls.async_shut_down(),
        ):
            with pytest.raises(CookControlError):
                await change
        for command in COMMANDS[1:]:
            with pytest.raises(CommandNotSentError, match="not allowed"):
                await session.async_send_cook_command(command)

    simulate(hub, scenario, access=access, override=override)
    assert hub.commands == []


def test_ordinary_controls_do_not_include_grill_controls():
    hub = simulated_grill()

    async def scenario(session):
        for command in COMMANDS[2:]:
            assert not session.controls.permits(command)
        await refused(session.controls.async_toggle_light(), "light_not_supported")
        await session.controls.async_start_timer(0, 5)

    simulate(hub, scenario, override=True)
    assert kinds(hub) == [0x02]


GRILL = {"access": ControlAccess.GRILL}
OVERRIDE = {**GRILL, "override": True}


def test_display_content_needs_the_device_to_support_it():
    hub = SimulatedHub()
    hub.capabilities = capabilities(interfaces=0, grill_limits=())
    hub.settings[22] = b"\x01"

    async def scenario(session):
        await session.controls.async_set_display_content("both")
        await session.controls.async_set_display_content("both")
        session.controls.reported = replace(session.controls.reported, display_content=False)
        await refused(
            session.controls.async_set_display_content("time_remaining"), "setting_unreadable"
        )

    simulate(hub, scenario)
    assert hub.commands == [(0x09, b"\x16\x01\x03")]


def test_a_refused_light_is_reported_while_a_target_read_is_open():
    hub = simulated_grill()
    hub.probes[0].update(state=ACTIVE, plan=1)
    hub.ignored = {0x0B}
    hub.refused = {0x09}

    async def scenario(session):
        assert session._probe_targets._reading is not None
        await refused(session.controls.async_toggle_light(), "not_confirmed")

    simulate(hub, scenario, **GRILL)


@pytest.mark.parametrize("known", [True, False])
def test_a_prompt_cook_report_still_leaves_space_before_the_light_command(known):
    hub = simulated_grill()
    sent = []

    async def scenario(session):
        send = hub.send

        async def record(data):
            now = asyncio.get_running_loop().time()
            sent.append((now, socket.decode_routed_message(data).type_value))
            await send(data)

        hub.send = record
        await session.controls.async_toggle_light()
        assert kinds(hub) == [0x09]
        index = next(i for i, (_, kind) in enumerate(sent) if kind == 0x09)
        assert sent[index - 1][1] == 0x05
        assert sent[index][0] - sent[index - 1][0] >= socket.SEND_SPACING

    simulate(hub, scenario, known=known, **GRILL)


@pytest.mark.parametrize(
    ("second", "reason"),
    [
        ("newer", None),
        ("probe changed", None),
        ("copy", None),
        ("frozen", "report_unclear"),
        ("conflict", "report_unclear"),
        ("late", "report_unclear"),
        ("reboot", "not_connected"),
        ("unsupported", "light_not_supported"),
        ("access reduced", "light_not_supported"),
    ],
)
def test_a_cook_push_during_the_light_reservation(second, reason):
    hub = simulated_grill()

    async def scenario(session):
        loop = asyncio.get_running_loop()
        report = hub.report
        pushed = []

        def push():
            pushed.append(loop.time())
            if second == "probe changed":
                hub.probes[0]["temperature"] += 1
            if second == "conflict":
                hub.timers[0] = (ACTIVE, 90000, 0)
                report_on_same_tick(hub, report)
                hub.timers.clear()
            if second in ("copy", "frozen"):
                report_on_same_tick(hub, report)
                return
            if second == "late":
                hub.uptime -= 2
                report()
                hub.uptime += 2
            if second == "reboot":
                hub.boot += 1
            if second == "unsupported":
                session.controls.reported = replace(session.controls.reported, light=False)
            if second == "access reduced":
                session.controls.access = ControlAccess.CONTROLS
            report()

        def answer():
            if second == "frozen":
                report_on_same_tick(hub, report, 6)
            else:
                report()
            loop.call_later(0.1, push)

        with patch.object(hub, "report", answer):
            if reason:
                await refused(session.controls.async_toggle_light(), reason)
                assert not hub.commands
            else:
                await session.controls.async_toggle_light()
                assert hub.commands == [(0x09, b"\x17\x01\x01")]
        assert len(pushed) == 1

    simulate(hub, scenario, known=True, **GRILL)


@pytest.mark.parametrize(
    ("delay", "start", "push", "offset"),
    [(16, 32, 5, 0.32), (13.279, 124.6, 10, 0.43)],
)
def test_a_light_toggle_is_not_replayed_if_the_reply_misses_the_deadline(
    delay, start, push, offset
):
    hub = SlowHub(0.2)
    hub.capabilities = capabilities()
    hub.mode = GRILL_MODE

    async def scenario(session):
        worker = asyncio.create_task(hub.work())
        asyncio.get_running_loop().call_later(start - 1, setattr, hub, "delay", delay)
        await asyncio.sleep(start)
        # A push and an older settings answer can both appear timely even
        # while several reads remain behind the unanswered light toggle.
        hub.push_reports(push, offset)
        await refused(session.controls.async_toggle_light(), "not_confirmed")
        assert session.controls.confirmed_changes == 0
        await hub.verify_delivery()
        assert hub.commands == [(0x09, b"\x17\x01\x01")]
        worker.cancel()

    simulate(hub, scenario, known=True, **GRILL)


@pytest.mark.parametrize("refuse", [False, True])
def test_the_light_is_switched_once(refuse):
    hub = simulated_grill()
    hub.refused = {0x09} if refuse else set()

    async def scenario(session):
        if refuse:
            await refused(session.controls.async_toggle_light(), "not_confirmed")
        else:
            await session.controls.async_toggle_light()

    simulate(hub, scenario, **GRILL)
    assert hub.commands == [(0x09, b"\x17\x01\x01")]


@pytest.mark.parametrize("version", [9, 10, 11])
def test_grill_temperature_changes_only_the_target_of_a_cooking_grill(version):
    hub = simulated_grill(version)

    async def scenario(session):
        await change_grill(session, 150)
        assert hub.grill_target == 1500
        await change_grill(session, 150)

    simulate(hub, scenario, **GRILL)
    assert kinds(hub) == [0x0C]


@pytest.mark.parametrize(
    "state",
    [
        {"power": b"\x00"},
        {"power": b"\x02"},
        {"mode": 0},
        {"mode": None},
        {"mode": 2},
        {"mode": MANUAL_MODE},
        {"grill_target": None},
    ],
)
def test_grill_temperature_is_never_sent_unless_the_grill_is_cooking_in_grill_mode(state):
    hub = simulated_grill()

    async def scenario(session):
        for key, value in state.items():
            setattr(hub, key, value)
        await refused(change_grill(session, 150), "grill_not_cooking")

    simulate(hub, scenario, **GRILL)
    assert hub.commands == []


@pytest.mark.parametrize(
    ("reported", "expected"),
    [
        ((), None),
        (((900, 3000),), (900, 3000)),
        (((900, 3000), (1000, 2500)), (1000, 2500)),
        (((900, 1000), (2000, 2500)), None),
        (((-400, 9000),), (600, 3160)),
    ],
)
def test_grill_limits_are_the_range_every_report_agrees_on(reported, expected):
    hub = simulated_grill()
    hub.capabilities = capabilities(grill_limits=reported)

    async def scenario(session):
        controls = session.controls
        limits = controls.grill_limits()
        assert (limits and (limits.minimum_dc, limits.maximum_dc)) == expected
        if expected is None:
            await refused(change_grill(session, 150), "grill_temperature_not_supported")
            return
        low, high = (f"{value / 10:g}" for value in expected)
        for value in (expected[0] / 10 - 1, expected[1] / 10 + 1, float("nan")):
            await refused(
                change_grill(session, value),
                "target_out_of_range",
                minimum=low,
                maximum=high,
                minimum_f=str(math.ceil(expected[0] * 0.18 + 32)),
                maximum_f=str(math.floor(expected[1] * 0.18 + 32)),
            )

    simulate(hub, scenario, **GRILL)
    assert hub.commands == []


def test_a_grill_temperature_needs_a_recent_choice_each_time():
    hub = simulated_grill()

    async def scenario(session):
        controls = session.controls
        await refused(controls.async_confirm_grill_temperature(), "grill_temperature_not_prepared")
        assert controls.prepared_grill_temperature() is None
        controls.prepare_grill_temperature(150)
        assert controls.prepared_grill_temperature() == 150
        await asyncio.sleep(60)
        assert controls.prepared_grill_temperature() is None
        await refused(controls.async_confirm_grill_temperature(), "grill_temperature_not_prepared")
        await change_grill(session, 150)
        await refused(controls.async_confirm_grill_temperature(), "grill_temperature_not_prepared")
        assert session.controls.permits(SetGrillTemperature(1600))
        await asyncio.sleep(3)
        assert not session.controls.permits(SetGrillTemperature(1600))

    simulate(hub, scenario, **GRILL)
    assert kinds(hub) == [0x0C]


@pytest.mark.parametrize("change", ["burner", "grill"])
@pytest.mark.parametrize("clock", ["repeated", "missing"])
def test_heat_is_never_changed_on_a_report_that_may_be_old(clock, change):
    """The grill's own clock must show that it made the report after the last one."""

    hub = simulated_grill(mode=MANUAL_MODE)

    async def scenario(session):
        original = hub.push

        def push(kind, payload=b""):
            if kind == 0x80:
                start = len(tlv(9, b"\x01\0\0\0"))
                end = start + len(tlv(10, bytes(8)))
                old = tlv(10, (1).to_bytes(8, "little")) if clock == "repeated" else b""
                payload = payload[:start] + old + payload[end:]
            original(kind, payload)

        with patch.object(hub, "push", push):
            if change == "burner":
                attempt = change_burner(session, 0, 6)
            else:
                hub.mode, hub.grill_target = GRILL_MODE, 1200
                attempt = change_grill(session, 150)
            await refused(attempt, "report_age_unknown")

    simulate(hub, scenario, **OVERRIDE)
    assert hub.commands == []


def test_an_ignored_grill_temperature_is_unconfirmed_and_never_resent():
    hub = simulated_grill()
    hub.ignored = {0x0C}

    async def scenario(session):
        await refused(change_grill(session, 150), "not_confirmed")
        await asyncio.sleep(60)

    simulate(hub, scenario, **GRILL)
    assert kinds(hub) == [0x0C]


async def change_grill(session, celsius):
    session.controls.prepare_grill_temperature(celsius)
    await session.controls.async_confirm_grill_temperature()


async def change_burner(session, index, level):
    session.controls.prepare_burner_level(index, level)
    await session.controls.async_confirm_burner_level()


@pytest.mark.parametrize("command", ["temperature", "burner", "shutdown"])
def test_grill_prechecks_never_poll_for_extra_reports(command):
    hub = simulated_grill(mode=MANUAL_MODE if command == "burner" else GRILL_MODE)

    async def scenario(session):
        sent = []
        send = hub.send

        async def trace(data):
            kind = socket.decode_routed_message(data).type_value
            sent.append(kind)
            if kind == 0x07 and 0x0C not in sent:
                # A prompt, unrelated report must not trigger an extra read while
                # we wait for the actual settings report.
                loop = asyncio.get_running_loop()
                loop.call_later(0.2, hub.report)
                loop.call_later(2, hub.push, 0x83, tlv(17, hub.power))
                return
            await send(data)

        hub.send = trace
        if command == "temperature":
            await change_grill(session, 150)
        elif command == "burner":
            await change_burner(session, 0, 6)
        else:
            session.controls.prepare_shutdown()
            await session.controls.async_shut_down()
        assert sent[:3] == [0x07, 0x05, 0x0C]
        assert kinds(hub) == [0x0C]

    simulate(hub, scenario, access=ControlAccess.GRILL, override=True)


def test_a_lit_burner_can_be_changed_and_turned_off_once_confirmed():
    hub = simulated_grill(mode=MANUAL_MODE)
    hub.burners[1][7] = 1

    async def scenario(session):
        session.controls.prepare_burner_level(0, 6)
        assert hub.commands == []
        await session.controls.async_confirm_burner_level()
        # Burner 1 changes. The locked one keeps its level and lock, the other stays off.
        assert hub.commands == [
            (
                0x0C,
                bytes.fromhex(
                    "010107"
                    "040c01010002010203018d040100"
                    "040c010101020102030171040101"
                    "040c010102020101030100040100"
                ),
            )
        ]
        await refused(session.controls.async_confirm_burner_level(), "burner_not_prepared")
        await change_burner(session, 0, 0)
        assert [row[3] for row in hub.burners] == [1, 2, 1]
        assert session.controls.confirmed_changes == 2

    simulate(hub, scenario, **OVERRIDE)
    assert kinds(hub) == [0x0C] * 2


@pytest.mark.parametrize(
    ("index", "level", "change"),
    [
        (2, 5, {}),  # Off, so this would open it.
        (3, 5, {}),
        (0, 0, {1: burner(1, state=1, flame=0, intensity=0)}),  # The last one lit.
        (0, 6, {0: burner(0, flame=0)}),
        (0, 6, {0: burner(0, flame=None)}),
        (0, 6, {0: burner(0, state=3)}),
        (0, 6, {0: burner(0, state=0)}),
        (0, 6, {0: burner(0, locked=1)}),
        (0, 6, {0: burner(0, locked=None)}),
        (0, 6, {1: burner(1, flame=0)}),
        (0, 6, {1: burner(1, state=3)}),
        (0, 6, {2: burner(2, state=1, flame=1, intensity=0)}),  # Off, with a flame.
        (0, 6, {2: burner(2, kind=BROILER, state=1, flame=1)}),
        (0, 6, {1: burner(1, intensity=None)}),
        (0, 6, {1: burner(2)}),
        (0, 6, {1: burner(1, kind=3)}),
        (0, 6, {2: burner(2, kind=BROILER)}),
        (0, 6, {0: burner(0, kind=BROILER, state=1), 1: burner(1), 2: burner(2)}),
    ],
)
def test_no_burner_is_changed_unless_every_one_is_clear(index, level, change):
    hub = simulated_grill(mode=MANUAL_MODE)

    async def scenario(session):
        for at, row in change.items():
            hub.burners[at] = row
        await refused(change_burner(session, index, level), "burner_unclear")

    simulate(hub, scenario, **OVERRIDE)
    assert hub.commands == []


def test_a_burner_without_levels_leaves_the_others_controllable_while_it_is_off():
    hub = simulated_grill(mode=MANUAL_MODE)
    hub.capabilities = capabilities(without_levels=(2,))

    async def scenario(session):
        await change_burner(session, 0, 6)
        # The burner without levels is sent as off, as it was.
        assert hub.commands[0][1][-14:] == bytes.fromhex("040c010102020101030100040100")
        await refused(change_burner(session, 2, 5), "burner_unclear")
        # Lit, its level is unknown, and every burner's level is sent together.
        hub.burners[2] = burner(2)
        for index, level in ((0, 5), (0, 0), (2, 6), (2, 0)):
            await refused(change_burner(session, index, level), "burner_unclear")

    simulate(hub, scenario, **OVERRIDE)
    assert kinds(hub) == [0x0C]


@pytest.mark.parametrize(("index", "level"), [(0, 5), (2, 0)])
def test_a_burner_already_at_that_level_says_so(index, level):
    hub = simulated_grill(mode=MANUAL_MODE)

    async def scenario(session):
        await refused(
            change_burner(session, index, level), "burner_already_set", number=str(index + 1)
        )

    simulate(hub, scenario, **OVERRIDE)
    assert hub.commands == []


def test_a_burner_change_is_not_confirmed_if_another_level_moved():
    hub = simulated_grill(mode=MANUAL_MODE)

    async def scenario(session):
        original = hub.set_mode

        def another_moves(payload):
            original(payload)
            hub.burners[1][4] = 141

        with patch.object(hub, "set_mode", another_moves):
            await refused(change_burner(session, 0, 6), "burner_not_confirmed")

    simulate(hub, scenario, **OVERRIDE)


def test_a_broiler_that_is_off_is_left_out():
    hub = simulated_grill(mode=MANUAL_MODE)
    hub.burners[2] = burner(2, kind=BROILER, state=1, flame=0, intensity=0)
    hub.capabilities = capabilities(burners=((0, MAIN), (1, SEAR), (2, BROILER)))

    async def scenario(session):
        await change_burner(session, 0, 1)

    simulate(hub, scenario, **OVERRIDE)
    assert len(hub.commands[0][1]) == 3 + 2 * 14


@pytest.mark.parametrize("state", [{"power": b"\x00"}, {"mode": GRILL_MODE}, {"burners": []}])
def test_burners_are_changed_only_while_cooking_in_manual_mode(state):
    hub = simulated_grill(mode=MANUAL_MODE)

    async def scenario(session):
        for key, value in state.items():
            setattr(hub, key, value)
        await refused(change_burner(session, 0, 6), "burner_unclear")

    simulate(hub, scenario, **OVERRIDE)
    assert hub.commands == []


def test_a_burner_change_needs_a_recent_choice_and_the_override():
    hub = simulated_grill(mode=MANUAL_MODE)

    async def scenario(session):
        controls = session.controls
        await refused(controls.async_confirm_burner_level(), "burner_not_prepared")
        controls.prepare_burner_level(0, 6)
        await asyncio.sleep(60)
        await refused(controls.async_confirm_burner_level(), "burner_not_prepared")
        for name, value in (
            ("burner_override", False),
            ("access", ControlAccess.CONTROLS),
            ("reported", replace(controls.reported, smart_valves=False)),
        ):
            with patch.object(controls, name, value):
                await refused(change_burner(session, 0, 6), "burner_not_supported")

    simulate(hub, scenario, **OVERRIDE)
    assert hub.commands == []


def test_the_connection_itself_refuses_a_stale_or_unsafe_burner_command():
    hub = simulated_grill(mode=MANUAL_MODE)
    now, lit = BurnerSetting(0, True, 113, False), BurnerSetting(0, True, 141, False)
    sear, closed = BurnerSetting(1, True, 113, False), BurnerSetting(2, False, 0, False)

    async def scenario(session):
        await session.controls._async_current_report()
        permits = session.controls.permits
        assert permits(SetBurners((lit, sear, closed), chosen_index=0, chosen_level=6))
        assert not permits(SetBurners((lit, sear, closed), chosen_index=1, chosen_level=6))
        assert not permits(SetBurners((lit, sear, closed), chosen_index=0, chosen_level=7))
        for unsafe in (
            (lit, sear),
            (now, sear, closed),  # Changes nothing.
            (lit, BurnerSetting(1, True, 141, False), closed),  # Changes two.
            (now, sear, BurnerSetting(2, True, 113, False)),  # Opens one.
            (now, sear, BurnerSetting(2, False, 1, False)),
            (BurnerSetting(0, True, 141, True), sear, closed),  # Locks it.
            (BurnerSetting(1, True, 141, False), sear, closed),  # Names another.
        ):
            assert not permits(SetBurners(unsafe, chosen_index=0, chosen_level=6))
        await asyncio.sleep(3)
        assert not permits(SetBurners((lit, sear, closed), chosen_index=0, chosen_level=6))
        session.controls.connection_closed()
        assert not permits(SetBurners((lit, sear, closed), chosen_index=0, chosen_level=6))

    simulate(hub, scenario, **OVERRIDE)
    assert hub.commands == []


@pytest.mark.parametrize(("level", "at", "flame"), [(0, 0, 1), (1, 0, 0), (1, 1, 0), (1, 2, 1)])
def test_a_burner_change_is_not_confirmed_unless_every_flame_matches(level, at, flame):
    hub = simulated_grill(mode=MANUAL_MODE)

    async def scenario(session):
        original = hub.set_mode

        def wrong_flame(payload):
            original(payload)
            hub.burners[at][6] = flame

        with patch.object(hub, "set_mode", wrong_flame):
            await refused(change_burner(session, 0, level), "burner_not_confirmed")
        assert hub.burners[0][3] == (2 if level else 1)

    simulate(hub, scenario, **OVERRIDE)
    assert kinds(hub) == [0x0C]


def test_a_confirmation_that_waited_too_long_is_not_sent():
    hub = simulated_grill(mode=MANUAL_MODE)

    async def scenario(session):
        controls = session.controls
        controls.prepare_burner_level(0, 6)
        controls.prepare_shutdown()
        async with controls._lock:
            await refused(controls.async_confirm_burner_level(), "change_busy")
            await refused(controls.async_shut_down(), "shutdown_busy")
            assert controls.prepared_burner_level(0) == 6 and controls.shutdown_prepared
            await asyncio.sleep(60)
        await refused(controls.async_confirm_burner_level(), "burner_not_prepared")
        await refused(controls.async_shut_down(), "shutdown_not_prepared")

    simulate(hub, scenario, **OVERRIDE)
    assert hub.commands == []


@pytest.mark.parametrize("answer", ["ignored", "refused", "vanished"])
def test_an_unconfirmed_burner_change_says_so_and_is_never_resent(answer):
    hub = simulated_grill(mode=MANUAL_MODE)

    async def scenario(session):
        if answer == "vanished":
            with patch.object(hub, "set_mode", lambda _payload: hub.burners.clear()):
                await refused(change_burner(session, 0, 6), "burner_not_confirmed")
        else:
            setattr(hub, answer, {0x0C})
            await refused(change_burner(session, 0, 6), "burner_not_confirmed")
        await asyncio.sleep(60)

    simulate(hub, scenario, **OVERRIDE)
    assert kinds(hub) == [0x0C]


def test_an_older_grill_is_never_sent_a_burner_command():
    hub = simulated_grill(10, mode=MANUAL_MODE)

    async def scenario(session):
        await refused(change_burner(session, 0, 6), "burner_not_supported")

    simulate(hub, scenario, **OVERRIDE)
    assert hub.commands == []


@pytest.mark.parametrize("version", [9, 10, 11])
@pytest.mark.parametrize("stopped", [b"\x00", b"\x02", b"\x03"])
def test_a_prepared_shutdown_is_sent_once_and_confirmed(version, stopped):
    hub = simulated_grill(version)
    hub.after_shutdown = stopped

    async def scenario(session):
        controls = session.controls
        controls.prepare_shutdown()
        await controls.async_shut_down()
        assert controls.confirmed_changes == 1
        await refused(controls.async_shut_down(), "shutdown_not_prepared")

    simulate(hub, scenario, **GRILL)
    assert kinds(hub) == [0x0C]


def test_shutdown_needs_a_recent_preparation_each_time():
    hub = simulated_grill()

    async def scenario(session):
        controls = session.controls
        await refused(controls.async_shut_down(), "shutdown_not_prepared")
        controls.prepare_shutdown()
        await asyncio.sleep(60)
        await refused(controls.async_shut_down(), "shutdown_not_prepared")

    simulate(hub, scenario, **GRILL)
    assert hub.commands == []


@pytest.mark.parametrize(
    "state", [{"power": b"\x00"}, {"power": b"\x02"}, {"power": b"\x09"}, {"mode": 0}]
)
def test_shutdown_is_sent_only_to_a_grill_that_is_cooking(state):
    hub = simulated_grill()
    for key, value in state.items():
        setattr(hub, key, value)

    async def scenario(session):
        session.controls.prepare_shutdown()
        await refused(session.controls.async_shut_down(), "shutdown_not_cooking")

    simulate(hub, scenario, **GRILL)
    assert hub.commands == []


def test_shutdown_uses_the_mode_the_grill_reports_now():
    hub = simulated_grill(mode=0)

    async def scenario(session):
        hub.mode = GRILL_MODE  # Started since the last report.
        session.controls.prepare_shutdown()
        await session.controls.async_shut_down()

    simulate(hub, scenario, **GRILL)
    assert kinds(hub) == [0x0C]


def test_an_answer_already_on_its_way_does_not_confirm_the_light():
    hub = simulated_grill()

    async def scenario(session):
        with patch.object(session, "async_send_cook_command") as send:

            async def crossed(_command):
                for _unasked in range(3):
                    session.controls.receive_settings({})
                session.controls.receive_error()

            send.side_effect = crossed
            await refused(session.controls.async_toggle_light(), "not_confirmed")

    simulate(hub, scenario, **GRILL)


def test_shutdown_is_not_sent_when_the_grill_does_not_answer():
    hub = simulated_grill()

    async def scenario(session):
        hub.ignored = {0x07}
        session.controls.prepare_shutdown()
        await refused(session.controls.async_shut_down(), "shutdown_not_sent")
        session._hub_away = True
        session.controls.prepare_shutdown()
        await refused(session.controls.async_shut_down(), "shutdown_not_sent")

    simulate(hub, scenario, **GRILL)
    assert hub.commands == []


@pytest.mark.parametrize("answer", ["ignored", "refused"])
def test_an_unconfirmed_shutdown_says_so_and_is_never_resent(answer):
    hub = simulated_grill()
    setattr(hub, answer, {0x0C})

    async def scenario(session):
        session.controls.prepare_shutdown()
        await refused(session.controls.async_shut_down(), "shutdown_not_confirmed")
        await asyncio.sleep(60)

    simulate(hub, scenario, **GRILL)
    assert kinds(hub) == [0x0C]


ADDRESS = "AA:BB:CC:DD:EE:FF"


def controlled_entry(hass, access, *, title="Genesis", model_id=8, override=False, version=11):
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=title,
        unique_id=ADDRESS,
        data={
            "address": ADDRESS,
            CONF_COMPANION_ID: DEVICE_ID,
            CONF_CLOUD_PASSWORD: "test-password",
            CONF_APPLIANCE_ID: APPLIANCE_ID,
            CONF_MESSAGE_VERSION: version,
            CONF_MODEL_ID: model_id,
        },
        options={}
        if access is None
        else WeberOptions(control_access=access, burner_override=override).as_dict(),
    )
    entry.add_to_hass(hass)
    return entry


@contextmanager
def connected_to(hub):
    with (
        patch("custom_components.weber_connect.coordinator.WeberCloudClient", _ScriptedCloudClient),
        patch.object(socket, "connect", AsyncMock(return_value=hub)),
        # These tests run in real time.
        patch.object(socket.WeberCloudSession, "async_space_sends", AsyncMock()),
    ):
        yield


async def set_up(hass, entry):
    assert await hass.config_entries.async_setup(entry.entry_id)
    async with asyncio.timeout(5):
        while not entry.runtime_data.coordinator.data["connected"]:
            await asyncio.sleep(0.02)
    await hass.async_block_till_done()


GRILL_KEYS = {
    "toggle_light",
    "prepare_shutdown",
    "confirm_shutdown",
    "set_grill_target",
    "confirm_grill_target",
}
BURNER_KEYS = {"confirm_burner", *(f"burner_{number}_set_level" for number in (1, 2, 3))}


@pytest.mark.parametrize("title", ["Genesis", "Connect Smart Grilling Hub", "Patio"])
@pytest.mark.parametrize(
    ("access", "override", "expected"),
    [
        (None, False, None),
        (ControlAccess.READ_ONLY, True, None),
        (ControlAccess.CONTROLS, True, set()),
        (ControlAccess.GRILL, False, GRILL_KEYS),
        (ControlAccess.GRILL, True, GRILL_KEYS | BURNER_KEYS),
    ],
)
@pytest.mark.usefixtures("enable_custom_integrations")
async def test_entities_follow_the_choice_and_the_reports_not_the_name(
    hass, title, access, override, expected
):
    entry = controlled_entry(hass, access, title=title, model_id=1, override=override)
    hub = simulated_grill(mode=MANUAL_MODE)
    with connected_to(hub):
        await set_up(hass, entry)
        items = er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
        controls = {
            item.unique_id.removeprefix(f"{ADDRESS}_")
            for item in items
            if item.domain in {"button", "number", "select", "switch", "text"}
        }
        if expected is None:
            assert controls == set()
        else:
            assert controls & (GRILL_KEYS | BURNER_KEYS) == expected
            assert {"timer_1_start", "probe_1_set_target", "display_content"} <= controls
        assert "sensor" in {item.domain for item in items}
        assert await hass.config_entries.async_unload(entry.entry_id)
    assert hub.commands == []


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_control_names_tell_the_controls_apart_and_sort_in_order(hass):
    entry = controlled_entry(hass, ControlAccess.GRILL, override=True)
    options = WeberOptions(
        control_access=ControlAccess.GRILL,
        burner_override=True,
        probe_names=("Brisket", "", "", ""),
    )
    hass.config_entries.async_update_entry(entry, options=options.as_dict())
    with connected_to(simulated_grill(mode=MANUAL_MODE)):
        await set_up(hass, entry)
        names = sorted(
            item.original_name
            for item in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
            if item.domain in CONTROL_PLATFORMS
        )
        assert await hass.config_entries.async_unload(entry.entry_id)

    def starting(*words):
        return [name for name in names if name.startswith(words)]

    # A phone cuts long names off, so what tells two controls apart comes first.
    assert starting("Burner") == [
        "Burner 1: choose level",
        "Burner 2: choose level",
        "Burner 3: choose level",
        "Burner change: confirm",
    ]
    assert starting("Grill target", "Shutdown") == [
        "Grill target 1: choose",
        "Grill target 2: confirm",
        "Shutdown 1: prepare",
        "Shutdown 2: confirm",
    ]
    assert starting("Timer 1") == ["Timer 1: length", "Timer 1: start", "Timer 1: stop"]
    assert starting("Probe 1") == [
        "Probe 1 target · Brisket",
        "Probe 1 target: clear · Brisket",
    ]
    assert starting("Probe 2") == ["Probe 2 target", "Probe 2 target: clear"]


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_the_shutdown_switch_shows_while_a_shutdown_can_be_confirmed(hass):
    entry = controlled_entry(hass, ControlAccess.GRILL)
    hub = simulated_grill()
    registry = er.async_get(hass)
    old = registry.async_get_or_create(
        "button", DOMAIN, f"{ADDRESS}_prepare_shutdown", config_entry=entry
    ).entity_id

    with connected_to(hub):
        await set_up(hass, entry)
        assert registry.async_get(old) is None
        switch = registry.async_get_entity_id("switch", DOMAIN, f"{ADDRESS}_prepare_shutdown")
        confirm = registry.async_get_entity_id("button", DOMAIN, f"{ADDRESS}_confirm_shutdown")

        async def turn(state):
            await hass.services.async_call(
                "switch", f"turn_{state}", {"entity_id": switch}, blocking=True
            )
            assert hass.states.get(switch).state == state

        async def refused():
            with pytest.raises(HomeAssistantError, match="Shutdown 1: prepare"):
                await hass.services.async_call(
                    "button", "press", {"entity_id": confirm}, blocking=True
                )

        assert hass.states.get(switch).state == "off"
        await turn("on")
        await turn("off")
        await refused()
        with (
            patch("custom_components.weber_connect.switch.PREPARED_WINDOW", 0.05),
            patch("custom_components.weber_connect.cook_controls.PREPARED_WINDOW", 0.05),
        ):
            await turn("on")
        changed = asyncio.Event()
        stop = async_track_state_change_event(hass, switch, callback(lambda _event: changed.set()))
        async with asyncio.timeout(5):
            await changed.wait()
        stop()
        assert hass.states.get(switch).state == "off"
        await refused()

        # Busy refusals leave the choice available for a deliberate retry.
        await turn("on")
        controls = entry.runtime_data.coordinator.cloud_session.controls
        async with controls._lock:
            with pytest.raises(HomeAssistantError, match="at the grill"):
                await hass.services.async_call(
                    "button", "press", {"entity_id": confirm}, blocking=True
                )
            assert hass.states.get(switch).state == "on"
            assert hub.commands == []
        await hass.services.async_call("button", "press", {"entity_id": confirm}, blocking=True)
        assert hass.states.get(switch).state == "off"
        assert [command for command, _payload in hub.commands] == [0x0C]
        assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_a_grill_with_an_unfamiliar_burner_gets_no_burner_controls(hass):
    entry = controlled_entry(hass, ControlAccess.GRILL, override=True)
    hub = simulated_grill(mode=MANUAL_MODE)
    hub.burners[2] = burner(2, kind=5, state=1, flame=0, intensity=0)
    with connected_to(hub):
        await set_up(hass, entry)
        items = er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
        keys = {item.unique_id.removeprefix(f"{ADDRESS}_") for item in items}
        assert keys & (GRILL_KEYS | BURNER_KEYS) == GRILL_KEYS
        assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_a_burner_without_levels_gets_no_level_control_of_its_own(hass):
    entry = controlled_entry(hass, ControlAccess.GRILL, override=True)
    hub = simulated_grill(mode=MANUAL_MODE)
    hub.capabilities = capabilities(without_levels=(2,))
    with connected_to(hub):
        await set_up(hass, entry)
        names = {
            item.original_name
            for item in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
            if item.domain in CONTROL_PLATFORMS and (item.original_name or "").startswith("Burner")
        }
        assert names == {
            "Burner 1: choose level",
            "Burner 2: choose level",
            "Burner change: confirm",
        }
        assert await hass.config_entries.async_unload(entry.entry_id)
    assert hub.commands == []


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_switching_down_removes_the_controls_and_keeps_the_readings(hass):
    entry = controlled_entry(hass, ControlAccess.GRILL, override=True)
    hub = simulated_grill(mode=MANUAL_MODE)
    registry = er.async_get(hass)

    def present():
        return {
            (item.domain in {"button", "number", "select", "switch", "text"}, item.unique_id)
            for item in er.async_entries_for_config_entry(registry, entry.entry_id)
        }

    def keys():
        return {key.removeprefix(f"{ADDRESS}_") for control, key in present() if control}

    with connected_to(hub):
        await set_up(hass, entry)
        readings = {key for control, key in present() if not control}
        assert keys() >= GRILL_KEYS | BURNER_KEYS
        for access, expected in (
            (ControlAccess.GRILL, GRILL_KEYS),
            (ControlAccess.CONTROLS, set()),
            (ControlAccess.READ_ONLY, None),
        ):
            hass.config_entries.async_update_entry(
                entry, options=WeberOptions(control_access=access).as_dict()
            )
            assert await hass.config_entries.async_unload(entry.entry_id)
            await set_up(hass, entry)
            if expected is None:
                assert keys() == set()
            else:
                assert keys() & (GRILL_KEYS | BURNER_KEYS) == expected
                assert "timer_1_start" in keys()
            assert {key for control, key in present() if not control} == readings
        assert await hass.config_entries.async_unload(entry.entry_id)
    assert hub.commands == []


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_home_assistant_entities_control_the_simulated_grill(hass):
    entry = controlled_entry(hass, ControlAccess.GRILL, override=True)
    hub = simulated_grill()
    hub.settings[22] = b"\x01"
    registry = er.async_get(hass)

    def entity_id(domain, key):
        return registry.async_get_entity_id(domain, DOMAIN, f"{ADDRESS}_{key}")

    async def call(domain, service, key, **data):
        await hass.services.async_call(
            domain, service, {"entity_id": entity_id(domain, key), **data}, blocking=True
        )
        await asyncio.sleep(0.05)

    def state(domain, key):
        return hass.states.get(entity_id(domain, key)).state

    with connected_to(hub):
        await set_up(hass, entry)
        await call("button", "press", "toggle_light")
        assert hub.commands[-1] == (0x09, b"\x17\x01\x01")
        assert state("select", "display_content") == "time_remaining"
        await call("select", "select_option", "display_content", option="probe_temperature")
        assert state("select", "display_content") == "probe_temperature"

        limits = hass.states.get(entity_id("number", "set_grill_target")).attributes
        assert (limits["min"], limits["max"]) == (90, 300)
        await call("number", "set_value", "set_grill_target", value=150)
        assert state("number", "set_grill_target") == "150.0"
        assert (hub.grill_target, state("sensor", "target_grill_temperature")) == (1200, "120.0")
        await call("button", "press", "confirm_grill_target")
        assert (hub.grill_target, state("sensor", "target_grill_temperature")) == (1500, "150.0")
        assert state("number", "set_grill_target") == "unknown"

        def to_confirm():
            return [state("number", f"burner_{number}_set_level") for number in (1, 2, 3)]

        def levels():
            return [state("sensor", f"burner_{number}_target_intensity") for number in (1, 2, 3)]

        assert (to_confirm(), levels()) == (["unknown"] * 3, ["5", "5", "0"])
        hub.mode = MANUAL_MODE
        sent = len(hub.commands)
        await call("number", "set_value", "burner_1_set_level", value=6)
        assert (len(hub.commands), levels()) == (sent, ["5", "5", "0"])
        with pytest.raises(ServiceValidationError, match="whole number"):
            await call("number", "set_value", "burner_1_set_level", value=0.5)
        assert to_confirm() == ["6", "unknown", "unknown"]
        await call("number", "set_value", "burner_2_set_level", value=0)
        assert to_confirm() == ["unknown", "0", "unknown"]
        await call("number", "set_value", "burner_1_set_level", value=6)
        assert (to_confirm(), len(hub.commands)) == (["6", "unknown", "unknown"], sent)
        with pytest.raises(HomeAssistantError, match="choice changed"):
            await call("button", "press", "confirm_burner")
        assert (to_confirm(), len(hub.commands)) == (["6", "unknown", "unknown"], sent)
        await asyncio.sleep(2)
        await call("button", "press", "confirm_burner")
        assert (to_confirm(), levels()) == (["unknown"] * 3, ["6", "5", "0"])

        with pytest.raises(HomeAssistantError, match="Shutdown 1: prepare"):
            await call("button", "press", "confirm_shutdown")
        await call("switch", "turn_on", "prepare_shutdown")
        assert state("switch", "prepare_shutdown") == "on"
        sent = len(hub.commands)
        await call("button", "press", "confirm_shutdown")
        assert hub.commands[sent:] == [(0x0C, b"\x01\x01\x00")]
        assert state("switch", "prepare_shutdown") == "off"
        assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_home_assistant_entities_control_the_simulated_hub(hass):
    address = ADDRESS
    entry = controlled_entry(
        hass, ControlAccess.CONTROLS, title="Connect Smart Grilling Hub", model_id=1, version=10
    )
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
        with pytest.raises(ServiceValidationError, match="whole number"):
            await call("number", "set_value", "timer_1_duration", value=1.9)
        assert hass.states.get(minutes).state == "7"

        assert registry.async_get(entity_id("button", "timer_2_start")).disabled
        unit, name = entity_id("select", "temperature_unit"), entity_id("text", "display_name")
        assert (hass.states.get(unit).state, hass.states.get(name).state) == ("celsius", "Hub")
        await call("select", "select_option", "temperature_unit", option="fahrenheit")
        with pytest.raises(HomeAssistantError, match="printable characters"):
            await call("text", "set_value", "display_name", value=" Patio ")
        with pytest.raises(HomeAssistantError, match=r"248 bytes.*[Aa]ccented.*emoji"):
            await call("text", "set_value", "display_name", value="é" * 125)
        assert hass.states.get(name).state == "Hub"
        await call("text", "set_value", "display_name", value="Patio")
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


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize(
    ("saved", "disabled", "expected"),
    [(25, True, 25), (45.0, False, 45), (None, True, 5), (9.5, False, 5), (1441, True, 5)],
)
async def test_timer_start_uses_saved_whole_minutes(hass, saved, disabled, expected):
    entry = controlled_entry(hass, ControlAccess.CONTROLS, version=10)
    registry = er.async_get(hass)
    duration = registry.async_get_or_create(
        "number",
        DOMAIN,
        f"{ADDRESS}_timer_2_duration",
        config_entry=entry,
        disabled_by=er.RegistryEntryDisabler.USER if disabled else None,
        suggested_object_id="custom_length",
    ).entity_id
    start = registry.async_get_or_create(
        "button", DOMAIN, f"{ADDRESS}_timer_2_start", config_entry=entry
    ).entity_id
    if saved is not None:
        stored = NumberExtraStoredData(1440, 1, 1, "min", saved)
        mock_restore_cache_with_extra_data(hass, [(State(duration, str(saved)), stored.as_dict())])

    hub = SimulatedHub()
    with connected_to(hub):
        await set_up(hass, entry)
        if disabled:
            assert hass.states.get(duration) is None
        else:
            assert float(hass.states.get(duration).state) == expected
        await hass.services.async_call("button", "press", {"entity_id": start}, blocking=True)
        assert hub.commands == [(2, b"\x01\x01" + (expected * 60_000).to_bytes(4, "little"))]
        assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_update_from_an_earlier_beta_reads_lengths_from_the_stored_file(hass, hass_storage):
    """Load the file Home Assistant saved, because its in-memory index changed in 2026.11."""

    entry = controlled_entry(hass, ControlAccess.CONTROLS, version=10)
    registry = er.async_get(hass)
    lengths = [
        registry.async_get_or_create(
            "number", DOMAIN, f"{ADDRESS}_timer_{number}_duration", config_entry=entry
        ).entity_id
        for number in (1, 2)
    ]
    hass_storage[restore_state.STORAGE_KEY] = {
        "version": restore_state.STORAGE_VERSION,
        "key": restore_state.STORAGE_KEY,
        "data": [
            {
                "state": State(entity_id, str(minutes)).as_dict(),
                "extra_data": NumberExtraStoredData(1440, 1, 1, "min", minutes).as_dict(),
                "last_seen": (dt_util.utcnow() - timedelta(days=days)).isoformat(),
            }
            # Home Assistant may have been off for longer than it keeps old states.
            for entity_id, minutes, days in zip(lengths, (7, 90), (0, 30), strict=True)
        ],
    }
    await restore_state.async_get(hass).async_load()

    with connected_to(SimulatedHub()):
        await set_up(hass, entry)
        assert entry.state is ConfigEntryState.LOADED
        assert [hass.states.get(entity_id).state for entity_id in lengths] == ["7", "90"]
        assert hass_storage[f"{DOMAIN}.timers.{entry.entry_id}"]["data"][:2] == [7, 90]
        assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize("newer", [False, True], ids=["before_2026_11", "from_2026_11"])
async def test_saved_lengths_are_read_through_each_home_assistant_lookup(hass, newer):
    """Offer only one version's lookup, so a missing one fails on every tested version."""

    entry = controlled_entry(hass, ControlAccess.CONTROLS, version=10)
    minutes = (
        er.async_get(hass)
        .async_get_or_create("number", DOMAIN, f"{ADDRESS}_timer_1_duration", config_entry=entry)
        .entity_id
    )
    extra = NumberExtraStoredData(1440, 1, 1, "min", 12)
    index = {minutes: restore_state.StoredState(State(minutes, "12"), extra, dt_util.utcnow())}
    saved = (
        SimpleNamespace(async_get_stored_state=index.get)
        if newer
        else SimpleNamespace(last_states=index)
    )
    with patch.object(restore_state, "async_get", return_value=saved):
        assert (await TimerLengths(hass, entry).async_load())[:2] == [12, 5]


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_changed_length_survives_disabled_entity_and_empty_restore_cache(hass):
    entry = controlled_entry(hass, ControlAccess.CONTROLS, version=10)
    registry = er.async_get(hass)
    hub = SimulatedHub()
    with connected_to(hub):
        await set_up(hass, entry)
        duration = registry.async_get_entity_id("number", DOMAIN, f"{ADDRESS}_timer_1_duration")
        start = registry.async_get_entity_id("button", DOMAIN, f"{ADDRESS}_timer_1_start")
        await hass.services.async_call(
            "number", "set_value", {"entity_id": duration, "value": 45}, blocking=True
        )
        assert await hass.config_entries.async_unload(entry.entry_id)
        registry.async_update_entity(duration, disabled_by=er.RegistryEntryDisabler.USER)
        mock_restore_cache_with_extra_data(hass, [])
        await set_up(hass, entry)
        assert registry.async_get(duration).disabled
        await hass.services.async_call("button", "press", {"entity_id": start}, blocking=True)
        assert hub.commands == [(2, b"\x00\x01" + (45 * 60_000).to_bytes(4, "little"))]
        assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize(
    ("key", "tag", "initial", "choice", "expected"),
    [("temperature_unit", 6, 0, "fahrenheit", 1), ("display_content", 22, 1, "both", 3)],
)
def test_unknown_display_setting_blocks_changes_until_recognized(
    key, tag, initial, choice, expected
):
    hub = SimulatedHub()
    hub.capabilities = capabilities(interfaces=0, grill_limits=())
    hub.settings.pop(tag, None)

    async def scenario(session):
        change = getattr(session.controls, f"async_set_{key}")
        await refused(change(choice), "setting_unreadable")
        hub.settings[tag] = b"\xff"
        await refused(change(choice), "setting_unreadable")
        assert hub.commands == []

        hub.settings[tag] = bytes([initial])
        send = session.async_send_cook_command

        async def setting_changed(command):
            session.controls.receive_settings({key: "unknown"})
            await send(command)

        with patch.object(session, "async_send_cook_command", setting_changed):
            await refused(change(choice), "setting_unreadable")
        assert hub.commands == []

        async def unrelated_report(command):
            session.controls.receive_settings({key: None, "battery_level": 50})
            await send(command)

        with patch.object(session, "async_send_cook_command", unrelated_report):
            await change(choice)

    simulate(hub, scenario)
    assert hub.commands == [(0x09, bytes([tag, 1, expected]))]


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_display_selectors_show_unknown_until_known_values_arrive(hass):
    from custom_components.weber_connect.select import WeberDisplayContent, WeberTemperatureUnit

    entry = controlled_entry(hass, ControlAccess.CONTROLS, version=10)
    hub = SimulatedHub()
    hub.capabilities = capabilities(interfaces=0, grill_limits=())
    hub.settings = {}
    registry = er.async_get(hass)

    def selections():
        return [
            hass.states.get(
                registry.async_get_entity_id("select", DOMAIN, f"{ADDRESS}_{key}")
            ).state
            for key in ("temperature_unit", "display_content")
        ]

    with connected_to(hub):
        await set_up(hass, entry)
        assert selections() == ["unknown", "unknown"]
        coordinator = entry.runtime_data.coordinator
        selectors = (
            WeberTemperatureUnit(coordinator, entry),
            WeberDisplayContent(coordinator, entry),
        )
        for unit, content, expected in (
            (7, 7, ["unknown", "unknown"]),
            (0, 1, ["celsius", "time_remaining"]),
            (255, 0, ["unknown", "unknown"]),
        ):
            hub.push(0x83, tlv(6, bytes([unit])) + tlv(22, bytes([content])))
            await hass.async_block_till_done()
            assert selections() == expected
            assert [entity.current_option for entity in selectors] == [
                None if value == "unknown" else value for value in expected
            ]
        assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize(
    "name",
    ["a" * 248, "é" * 124, "🔥" * 62, "A B" + "é" * 122 + "C"],
    ids=["ascii", "accent", "emoji", "mixed"],
)
def test_display_name_byte_limit_never_truncates(name):
    hub = SimulatedHub()

    async def scenario(session):
        change = session.controls.async_set_display_name
        await change(name)
        await refused(change(name + "a"), "name_invalid")
        await refused(change(name + "é"), "name_invalid")
        await refused(change(name + "🔥"), "name_invalid")
        for invalid in (" ", " Hub", "Hub ", "a\tb", "a\nb", "\tHub", "Hub\n", "\x00", "\ud800"):
            await refused(change(invalid), "name_invalid_characters")

    simulate(hub, scenario)
    assert hub.commands == [(0x09, b"\x07\xf8" + name.encode())]


class BackloggedHub(HoldingHub):
    """Each message releases the oldest held one, and a close pair leaves one more held.

    Recordings from a real Hub show both. It also reports by itself every ten seconds.
    """

    def __init__(self) -> None:
        super().__init__(0)
        self.sent_at: list[tuple[float, int]] = []

    async def send(self, data: bytes) -> None:
        now = asyncio.get_running_loop().time()
        if self.sent_at and now - self.sent_at[-1][0] < 0.12:
            self.behind = min(self.behind + 1, 6)
        self.sent_at.append((now, socket.decode_routed_message(data).type_value))
        await super().send(data)

    def report_every_ten_seconds(self) -> None:
        self.report()
        asyncio.get_running_loop().call_later(10, self.report_every_ten_seconds)


@pytest.mark.parametrize("behind", [0, 3, 6])
def test_timer_pairs_then_probe_replacements_with_bursts_do_not_build_a_queue(behind):
    # Exercise both stops in the physical workload. Multiple snapshots from
    # one push must not cancel the read that releases a delayed check.
    hub = BackloggedHub()
    report = hub.report

    def report_burst():
        probe = hub.probes[0]
        if probe["state"] not in (ACTIVE, ACTIVE_FIXED):
            probe.pop("extra", None)
            report()
            return
        probe.update(
            state=ACTIVE_FIXED, extra=probe_times(600000 if "extra" in probe else 0, hub.uptime + 1)
        )
        report()
        probe["extra"] = probe_times(600000, hub.uptime + 1)
        report()

    async def scenario(session):
        hub.report = report_burst
        hub.report_every_ten_seconds()
        await asyncio.sleep(303)
        read = socket.encode_routed_message(DEVICE_ID, APPLIANCE_ID, 1, 0x05, b"")
        hub.behind, hub.held = behind, [read] * behind
        controls = session.controls
        check = session.async_takes_requests
        costs = []

        async def count_requests():
            start = session.sent_requests
            answered = await check()
            costs.append(session.sent_requests - start)
            return answered

        session.async_takes_requests = count_requests
        for _ in range(6):
            await controls.async_start_timer(0, 7)
            await asyncio.sleep(0.48)
            await controls.async_cancel_timer(0)
            await asyncio.sleep(0.48)
        for step in range(10):
            for target in (140, 160, None, 180, None):
                if target is None:
                    await controls.async_clear_probe_target(0)
                else:
                    await controls.async_set_probe_target(0, (target + step - 32) / 1.8)
                await asyncio.sleep(0.48)
        assert (controls.confirmed_changes, controls.unconfirmed_changes) == (72, 0)
        assert session._probe_targets.read_counts["matched"] == 30
        assert hub.probes[0]["state"] == PROBED
        assert kinds(hub) == [2] * 12 + [4, 1, 1, 4, 1, 1, 4, 1, 1] * 10
        assert len(costs) == 62 and max(costs) <= behind + 1
        assert len(hub.held) == hub.behind == behind

    simulate(hub, scenario, known=True)


@pytest.mark.parametrize(
    ("delay", "push", "offset", "slowdown", "access"),
    [
        (7, 10, 1, False, ControlAccess.CONTROLS),
        (12, 10, 8, False, ControlAccess.CONTROLS),
        (16, 11, 10.5, False, ControlAccess.READ_ONLY),
        (9, 10, 1, True, ControlAccess.CONTROLS),
        (12, 1, 1, True, ControlAccess.READ_ONLY),
        (16, 11, 1, True, ControlAccess.CONTROLS),
    ],
)
def test_cook_pushes_cannot_hide_a_stalled_settings_poll(delay, push, offset, slowdown, access):
    hub = SlowHub(0.1 if slowdown else delay)

    async def scenario(session):
        worker = asyncio.create_task(hub.work())
        hub.push_reports(push, offset)
        if slowdown:
            await asyncio.sleep(60)
            hub.delay = delay
        before = len(hub.reads)
        for _ in range(3):
            await asyncio.sleep(180)
            assert hub.reads[before:].count(0x07) >= 2
            before = len(hub.reads)
        assert not hub.commands
        await hub.verify_delivery()
        worker.cancel()

    simulate(hub, scenario, access=access, known=access is ControlAccess.CONTROLS)


@pytest.mark.parametrize(
    ("delay", "push", "access"),
    [
        (7, (1, 0.05), ControlAccess.CONTROLS),
        (16, (10, 0.5), ControlAccess.CONTROLS),
        (10, (10, 0.55), ControlAccess.READ_ONLY),
    ],
)
def test_probe_report_during_subscription_does_not_overfill_the_inbox(delay, push, access):
    hub = SlowHub(delay)
    hub.probes[0].update(state=ACTIVE, plan=1)
    send = hub.send

    async def subscribe(data):
        if not hub.issued:
            # The first push arrives before the worker even starts.
            hub.push_reports(*push)
        await send(data)

    hub.send = subscribe

    async def scenario(session):
        assert not hub.dropped
        worker = asyncio.create_task(hub.work())
        await asyncio.sleep(300)
        assert 0x0B in hub.reads
        assert hub.reads.count(0x07) >= 3
        await hub.verify_delivery()
        worker.cancel()

    simulate(hub, scenario, access=access, known=access is ControlAccess.CONTROLS)


def test_prompt_subscription_answer_releases_a_deferred_probe_read():
    hub = SlowHub(0.1)
    hub.probes[0].update(state=ACTIVE, plan=1)

    async def scenario(session):
        worker = asyncio.create_task(hub.work())
        await asyncio.sleep(2)
        assert hub.reads == [0x05, 0x0E, 0x07, 0x0B]
        await hub.verify_delivery()
        worker.cancel()

    simulate(hub, scenario, known=True)


@pytest.mark.parametrize(
    ("delay", "push", "access"),
    [
        (10, None, ControlAccess.CONTROLS),
        (12, (10, 1), ControlAccess.CONTROLS),
        (16, (10, 1), ControlAccess.CONTROLS),
        # The second push arrives within half a second of the settings retry.
        (10, (9.9, 0.05), ControlAccess.READ_ONLY),
    ],
)
def test_background_target_discovery_shares_slow_poll_turns(delay, push, access):
    hub = SlowHub(delay)

    async def scenario(session):
        worker = asyncio.create_task(hub.work())
        if push:
            hub.push_reports(*push)
        for slot in range(4):
            hub.probes[slot] = hub.free_probe() | {"state": ACTIVE, "plan": slot + 1}
        await asyncio.sleep(600)
        assert {
            frame.payload[1]
            for raw in hub.processed
            if (frame := socket.decode_routed_message(raw)).type_value == 0x0B
        } == set(range(4))
        assert hub.reads.count(0x07) >= 6
        await hub.verify_delivery()
        worker.cancel()

    simulate(
        hub,
        scenario,
        access=access,
        known=access is ControlAccess.CONTROLS,
        errors=[] if push else [SILENCE_ERROR],
    )


@pytest.mark.parametrize("behind", range(7))
def test_repeated_target_replacements_never_fall_further_behind(behind):
    # A real Hub reached 145 to 165 °F, but Home Assistant asked for the new target
    # too late to confirm it. Reads had slowed to one every 20 seconds.
    hub = BackloggedHub()

    async def scenario(session):
        loop = asyncio.get_running_loop()
        hub.report_every_ten_seconds()
        await asyncio.sleep(30)
        read = socket.encode_routed_message(DEVICE_ID, APPLIANCE_ID, 1, 0x05, b"")
        hub.behind, hub.held = behind, [read] * behind
        for number in range(12):
            started = loop.time()
            await session.controls.async_set_probe_target(0, 60 + number)
            assert loop.time() - started < 60
            await asyncio.sleep(3 + number)
        assert session.controls.confirmed_changes == 23
        assert session.controls.unconfirmed_changes == 0
        assert kinds(hub) == [0x04, 0x01, *[0x01, 0x04, 0x01] * 11]
        assert hub.behind <= behind

    simulate(hub, scenario, known=True)


@pytest.mark.parametrize("behind", range(8))
def test_a_lost_question_does_not_strand_a_replacement_behind_held_messages(behind):
    # A real Hub changed the target, but its reports came only after later messages.
    # Waiting twenty seconds between reads left the new target unconfirmed.
    hub = HoldingHub(0)

    async def scenario(session):
        loop = asyncio.get_running_loop()

        def report_every_ten_seconds():
            hub.report()
            loop.call_later(10, report_every_ten_seconds)

        await asyncio.sleep(30)
        await session.controls.async_set_probe_target(0, 63)
        await asyncio.sleep(5)
        report_every_ten_seconds()
        read = socket.encode_routed_message(DEVICE_ID, APPLIANCE_ID, 1, 0x05, b"")
        hub.behind, hub.held = behind, [read] * behind
        send = hub.send
        lost = []

        async def lose_the_first_question(data):
            if socket.decode_routed_message(data).type_value == 0x0E and not lost:
                lost.append(data)
            else:
                await send(data)

        hub.send = lose_the_first_question
        hub.commands.clear()
        started = loop.time()
        await session.controls.async_set_probe_target(0, 74)
        assert lost and loop.time() - started < 60
        assert kinds(hub) == [0x01, 0x04, 0x01]
        assert hub.probes[0]["state"] == ACTIVE
        assert session.controls.confirmed_changes == 3
        assert session.controls.unconfirmed_changes == 0

    simulate(hub, scenario, known=True)


@pytest.mark.parametrize(
    ("slowdown", "push_interval", "first_push", "delay", "probe", "start"),
    [
        ("steady", 0.5, 0.05, 4, True, 12),
        ("steady", 0.5, 0.6, 4.4, False, 12),
        ("steady", 8.63, 0.86, 3.87, False, 40.47),
        ("steady", 0.65, 0.15, 3, True, 53),
        ("steady", 1.303, 0.863, 8.43, True, 35.838),
        ("steady", 11.972, 1.135, 8.028, True, 35.805),
        ("steady", 6.419, 1.31, 8.147, True, 47.867),
        # A single slow check can also leave no work at all in the inbox.
        ("before check", 10.491, 1.536, 7.824, False, 44.918),
        # Pushes can land right after both the check and its first extra read.
        ("before check", 2.34, 0.37, 6.187, True, 54.07),
        ("before check", 2.5, 0.08, 7.42, False, 54.07),
        ("during poll", 3.378, 0.482, 5.335, False, 61.323),
        ("during poll", 1.25, 0.08, 5.332, False, 61.323),
        ("quick status", 0.649, 0.089, 7.34, True, 79.181),
        ("steady", 2, 1, 4, True, 60),
        ("steady", 0.65, 0.15, 4, True, 63),
        ("steady", 0.5, 0.05, 5, True, 65),
        ("quick status", 0.79, 1.58, 3.97, True, 91.67),
        ("quick status", 1.2, 0.6, 3, True, 60),
        ("quick status", 1.2, 0.78, 4.4, True, 60),
        ("during poll", 2, 1.55, 3, True, 60),
        ("during poll", 2.4, 1.55, 3, False, 60),
    ],
)
def test_slow_hub_does_not_overflow_when_a_change_overlaps_polling(
    slowdown, push_interval, first_push, delay, probe, start
):
    # A previous poll can answer right after the check starts. A repeated
    # question can also get a quick answer that belongs to the first attempt.
    check_slow_changes(slowdown, push_interval, first_push, delay, probe, start=start)


@pytest.mark.parametrize(
    ("delay", "interval", "offset", "start", "slowdown"),
    [
        (7.98, 12.256, 0.352, 68.928, False),
        (7.906, 10.229, 0.473, 71.954, False),
        (6.615, 10.557, 1.186, 61.667, True),
        (7.653, 3.764, 0.972, 35.62, False),
        (7.906, 10.229, 0.473, 71.954, True),
        (8.223, 6.342, 0.327, 79.904, True),
        (7.533, 2.86, 1.652, 69.897, True),
        (7.278, 2.482, 0.465, 53.906, True),
        (7.943, 4.657, 0.455, 76.116, True),
    ],
)
def test_settings_and_cook_polls_fit_around_two_changes(delay, interval, offset, start, slowdown):
    hub = SlowHub(0.2 if slowdown else delay)

    async def scenario(session):
        worker = asyncio.create_task(hub.work())
        if slowdown:
            asyncio.get_running_loop().call_later(start - 1, setattr, hub, "delay", delay)
        await asyncio.sleep(start)
        hub.push_reports(interval, offset)
        await session.controls.async_set_display_name("Patio")
        await session.controls.async_set_display_name("Hub")
        assert kinds(hub) == [0x09, 0x09]
        assert session.controls.confirmed_changes == 2
        await hub.verify_delivery()
        worker.cancel()

    simulate(hub, scenario, known=True)


@pytest.mark.parametrize(
    ("delay", "interval", "offset"), [(4.8, 1, 0.6), (5, 1, 0.15), (5, 5, 0.15)]
)
def test_a_slow_hub_has_room_for_each_step_of_a_replacement(delay, interval, offset):
    hub = SlowHub(delay)

    async def scenario(session):
        worker = asyncio.create_task(hub.work())
        await asyncio.sleep(60)
        hub.push_reports(interval, offset)
        await session.controls.async_set_probe_target(0, 60)
        await session.controls.async_set_probe_target(0, 61)
        assert kinds(hub) == [0x04, 0x01, 0x01, 0x04, 0x01]
        assert session.controls.confirmed_changes == 3
        await hub.verify_delivery()
        worker.cancel()

    simulate(hub, scenario, known=True)


@pytest.mark.parametrize(
    ("speed", "wait", "push", "offset"),
    [
        (5, 0, 0.5, 0.08),  # Continuous unsolicited reports.
        (4, 11, 0.5, 0.08),  # A regular poll still ahead of the question.
        (4.424, 6.114, 11.53, 0.32),  # A slow answer just after an unrelated poll.
        (6, 0, 9.9, 0.07),  # A slow answer just after an extra read.
        (7, 11, 0.5, 0.07),  # A push can hide a queued read across command steps.
    ],
)
def test_a_retried_check_cannot_flood_a_slow_receiver(speed, wait, push, offset):
    hub = SlowHub(0.1)
    hub.probes[0].update(state=ACTIVE, plan=3)

    async def scenario(session):
        worker = asyncio.create_task(hub.work())
        await asyncio.sleep(60)
        await clear_after_three_questions(hub, session)
        hub.delay = speed
        hub.push_reports(push, offset)
        await asyncio.sleep(wait)
        await session.controls.async_set_probe_target(0, 82.8)
        await session.controls.async_clear_probe_target(0)
        assert session.controls.confirmed_changes == 3
        assert kinds(hub) == [0x01, 0x04, 0x01, 0x01]
        await hub.verify_delivery()
        worker.cancel()

    simulate(hub, scenario, known=True)


@pytest.mark.parametrize(
    ("delay", "interval", "offset", "start"),
    [
        (4.2, 5, 2.7, 7.6),  # A push while a settings poll is queued.
        (3.8, 11.8, 1.6, 4.9),  # An answer near a routine poll.
        (6.8, 2.8, 0.4, 3.1),  # Independent pushes around a paced read.
        (7.9, 2.8, 3, 2.9),  # An apparently quick second reply.
        (8.5, 11.2, 2.1, 25.3),  # Several polls before the command.
    ],
)
def test_a_late_answer_near_another_read_cannot_fill_a_slow_inbox(delay, interval, offset, start):
    # The Hub slows down after connection. Pushes continue while it works
    # through settings, capabilities and a plan that is never reported ready.
    hub = SlowHub(delay)
    hub.reports_stored_plan = False
    queued_send = hub.send
    hub.send = lambda data: SimulatedHub.send(hub, data)

    async def scenario(session):
        await asyncio.sleep(25)
        hub.send = queued_send
        hub.push_reports(interval, offset)
        worker = asyncio.create_task(hub.work())
        try:
            await asyncio.sleep(start)
            await session.controls.async_set_probe_target(0, 60.6)
            await session.controls.async_clear_probe_target(0)
            assert session.controls.confirmed_changes == 2
            assert kinds(hub) == [0x04, 0x01, 0x01]
            await hub.verify_delivery()
        finally:
            worker.cancel()

    simulate(hub, scenario, known=True)


@pytest.mark.parametrize("delay", [0.1, 0.5, 2, 4.4])
@pytest.mark.parametrize("lost", [1, 2, 3])
@pytest.mark.parametrize("congested", [False, True])
def test_lost_settings_replies_do_not_leave_a_recovered_hub_on_shared_turns(delay, lost, congested):
    hub = SlowHub(delay)
    process = hub.process
    replies = {0x05: [], 0x07: []}
    missed = []

    async def scenario(session):
        worker = asyncio.create_task(hub.work())
        loop = asyncio.get_running_loop()
        await asyncio.sleep(40)
        session._pacing.defer(8)
        session._pacing.congested = congested

        def record(data):
            kind = socket.decode_routed_message(data).type_value
            if kind == 0x07 and missed.count(kind) < lost:
                missed.append(kind)
                return
            if kind == 0x05 and loop.time() > 185 and kind not in missed:
                missed.append(kind)
                return
            if kind in replies:
                replies[kind].append(loop.time())
            process(data)

        hub.process = record
        await asyncio.sleep(120)
        assert not session._pacing.busy
        if delay <= 0.5:
            assert not session._idle_backoff
            for times in replies.values():
                assert max(b - a for a, b in pairwise(times[-3:])) <= 11
        # Missing a later cook reply must not leave the reading stale.
        await asyncio.sleep(100)
        assert missed == [0x07] * lost + [0x05]
        assert max(b - a for a, b in pairwise(replies[0x05])) < socket.CLOUD_READING_MAX_AGE
        await hub.verify_delivery()
        worker.cancel()

    simulate(hub, scenario, known=True)


@pytest.mark.parametrize(
    ("speed", "expired"),
    [(3, 0), (4.4, 0), (7, 0), (8, 0), (9, 0), (9.5, 0), (9.6, 0), (10.2, 1), (11, 1), (16, 21)],
)
def test_a_lost_settings_poll_cannot_be_starved_by_cook_reads(speed, expired):
    hub = SlowHub(speed)
    sent = []
    send = hub.send

    async def drop_one(data):
        if socket.decode_routed_message(data).type_value == 0x07:
            sent.append(asyncio.get_running_loop().time())
            if len(sent) == 4:
                return
        await send(data)

    hub.send = drop_one

    async def scenario(session):
        worker = asyncio.create_task(hub.work())
        await asyncio.sleep(600)
        assert len(sent) >= 6
        # Even with a capability retry, one settings request every four turns.
        assert (
            max(b - a for a, b in pairwise(sent[2:]))
            <= 4 * max(speed + 0.5, socket.STATUS_INTERVAL) + 0.1
        )
        assert hub.reads.count(0x07) >= len(sent) - 4
        await hub.verify_delivery()
        worker.cancel()

    simulate(hub, scenario, known=True, errors=[SILENCE_ERROR] * expired)


@pytest.mark.parametrize(
    ("delay", "lost_question", "probe"),
    [(4, True, False), (7, True, False), (8, False, False), (11, False, True), (16, False, True)],
)
@pytest.mark.parametrize("settle", [0, 60])
def test_a_prompt_push_after_each_read_does_not_overflow_a_slow_inbox(
    delay, lost_question, probe, settle
):
    hub = SlowHub(delay)
    hub.reports_stored_plan = False
    hub.send = lambda raw: SimulatedHub.send(hub, raw)

    async def scenario(session):
        await asyncio.sleep(settle)
        loop = asyncio.get_running_loop()
        attempts = 0

        def settings():
            hub.push(0x83, tlv(4, hub.cloud) + tlv(17, hub.power))

        async def send(data):
            nonlocal attempts
            attempts += 1
            kind = socket.decode_routed_message(data).type_value
            if attempts == 1 and lost_question:
                assert kind == 0x0E
                return
            await SlowHub.send(hub, data)
            if kind in READS and attempts > 1:
                loop.call_later(0.08, hub.report)
                loop.call_later(0.08, settings)

        hub.send = send
        loop.call_later(7.1, settings)
        loop.call_later(7.16, hub.report)
        worker = asyncio.create_task(hub.work())
        try:
            if delay == 16:
                await refused(session.controls.async_set_probe_target(0, 60), "not_confirmed")
            elif probe:
                await session.controls.async_set_probe_target(0, 60)
                await session.controls.async_clear_probe_target(0)
            else:
                await session.controls.async_start_timer(0, 7)
                await session.controls.async_cancel_timer(0)

            await hub.verify_delivery()
        finally:
            worker.cancel()
        assert kinds(hub) == ([4, 1] if delay == 16 else [4, 1, 1] if probe else [2, 2])

    simulate(hub, scenario, known=True)


@pytest.mark.parametrize("wake", [False, True])
def test_first_late_settings_answer_times_the_next_turn_before_a_cook_retry(wake):
    hub = SlowHub(0.1)
    process = hub.process
    replies = []

    def record(data):
        if socket.decode_routed_message(data).type_value == 0x05:
            replies.append(asyncio.get_running_loop().time())
        process(data)

    async def scenario(session):
        worker = asyncio.create_task(hub.work())
        await asyncio.sleep(45)
        hub.process = record
        hub.delay = 11
        await asyncio.sleep(11)
        assert 0x05 in session._unanswered and 0x07 in session._unanswered
        before = len(hub.issued)
        if wake:
            session.async_wake()
        await asyncio.sleep(6)
        # The earlier settings answer has arrived, but the cook read is
        # still pending. Even an explicit wake must not add a third read.
        assert len(hub.issued) == before
        assert 0x07 not in session._unanswered and 0x05 in session._unanswered
        assert session._pacing.interval == 11 + socket.SEND_SPACING
        await asyncio.sleep(180)
        assert len(replies) >= 7
        assert max(b - a for a, b in pairwise(replies)) < socket.CLOUD_READING_MAX_AGE
        await hub.verify_delivery()
        worker.cancel()

    simulate(hub, scenario, known=True)


@pytest.mark.parametrize(
    ("initial", "start", "speed", "expired"),
    [
        (0.1, 60, 9, 0),
        (0.1, 60, 10, 0),
        (0.1, 60, 10.2, 0),
        (0.1, 60, 16, 20),
        # Settings outstanding when the cook read goes out.
        (0.2, 237, 10, 0),
        (0.2, 237, 11, 0),
        (0.2, 237, 16, 16),
        # Cook outstanding when the settings read goes out. At 10.5 s,
        # subtracting two clock values can round just below ten seconds.
        (0.35, 239.75, 10, 0),
        (0.35, 239.75, 10.5, 0),
        (0.35, 239.75, 14, 0),
        (0.35, 239.75, 20, 16),
        # An older reply at the retry boundary is not evidence that the
        # receiver can service independent settings and cook reads again.
        (4, 132, 10, 0),
        (4, 119, 12, 0),
        (8, 119, 12, 0),
        (10, 132, 10.25, 1),
        (10.5, 69.5, 10, 1),
        (1, 86, 20, 17),
        (9.5, 149, 20, 17),
        (10.5, 238.75, 19, 18),
        (12, 119, 19, 18),
    ],
)
def test_idle_polls_share_capacity_when_the_service_time_changes(initial, start, speed, expired):
    hub = SlowHub(initial)

    async def scenario(session):
        worker = asyncio.create_task(hub.work())
        await asyncio.sleep(start)
        before = len(hub.reads)
        hub.delay = speed
        await asyncio.sleep(600)
        # Count the trailing messages too. Both polls must keep getting turns.
        await hub.verify_delivery()
        assert hub.reads[before:].count(0x07) >= 14
        assert hub.reads[before:].count(0x05) >= 14
        assert not hub.commands
        worker.cancel()

    simulate(hub, scenario, known=True, errors=[SILENCE_ERROR] * expired)


@pytest.mark.parametrize(
    ("initial", "start", "middle", "span", "final", "expired"),
    [
        (0.63, 30.05, 18.39, 54.94, 5.84, 2),
        (19.55, 202.44, 12.97, 87.09, 19, 23),
        (9.5, 170.53, 10, 181.35, 5.35, 0),
    ],
)
def test_another_slowdown_during_recovery_cannot_fill_the_inbox(
    initial, start, middle, span, final, expired
):
    hub = SlowHub(initial)

    async def scenario(session):
        worker = asyncio.create_task(hub.work())
        await asyncio.sleep(start)
        hub.delay = middle
        await asyncio.sleep(span)
        hub.delay = final
        before = len(hub.reads)
        await asyncio.sleep(600)
        await hub.verify_delivery()
        assert hub.reads[before:].count(0x05) >= 14
        assert hub.reads[before:].count(0x07) >= 14
        assert not hub.commands
        worker.cancel()

    simulate(hub, scenario, known=True, errors=[SILENCE_ERROR] * expired)


@pytest.mark.parametrize(
    ("version", "delay", "missing", "expired"),
    [
        (10, 20, None, 19),
        (11, 20, None, 19),
        (11, 14.5, None, 2),
        (10, 12, 0x05, 3),
        (10, 20, 0x05, 20),
        (11, 8, 0x05, 2),
        (11, 12, 0x05, 3),
        (11, 20, 0x05, 19),
        (11, 19.5, 0x07, 18),
        (11, 20, 0x0E, 19),
    ],
)
def test_late_subscription_and_version_trials_share_capacity(version, delay, missing, expired):
    hub = SlowHub(delay)
    hub.version = version
    process = hub.process
    skipped = []

    def answer(data):
        kind = socket.decode_routed_message(data).type_value
        if kind == missing and not skipped:
            skipped.append(kind)
        else:
            process(data)

    hub.process = answer

    async def scenario(session):
        worker = asyncio.create_task(hub.work())
        if missing is None and delay == 20:
            for _ in range(3):
                await asyncio.sleep(6)
                session.async_wake()
            await asyncio.sleep(1)
            # The initial three reads and one retry fill the receiver.
            assert len(hub.issued) == 4
            await asyncio.sleep(581)
        else:
            await asyncio.sleep(600)
        await hub.verify_delivery()
        assert skipped == ([] if missing is None else [missing])
        assert hub.reads.count(0x07) >= 10
        assert hub.reads.count(0x05) >= 15
        assert session._confirmed_status_version == version
        if missing != 0x05:
            # The original version answered before the next turn.
            assert {socket.decode_routed_message(raw).message_version for raw in hub.issued} == {
                version
            }
        assert not hub.commands
        worker.cancel()

    simulate(hub, scenario, known=True, errors=[SILENCE_ERROR] * expired)


@pytest.mark.parametrize(
    ("version", "delay", "expired"),
    [
        (10, 0.1, 40),
        (10, 8, 42),
        (10, 16, 44),
        (10, 20, 45),
        (11, 0.1, 40),
        (11, 4, 41),
        (11, 12, 43),
        (11, 20, 45),
    ],
)
def test_version_retries_cannot_starve_settings_without_cook_replies(version, delay, expired):
    hub = SlowHub(delay)
    hub.version = version
    hub.ignored = {0x05}

    async def scenario(session):
        worker = asyncio.create_task(hub.work())
        await asyncio.sleep(600)
        await hub.verify_delivery()
        assert hub.reads.count(0x07) >= 10
        assert hub.reads.count(0x05) >= 15
        assert not session.cook_commands_ready
        assert not hub.commands
        worker.cancel()

    simulate(hub, scenario, known=True, errors=[SILENCE_ERROR] * expired)


@pytest.mark.parametrize("delay", [0.1, 0.5, 0.8, 1, 2, 4, 4.5])
@pytest.mark.parametrize("access", [ControlAccess.READ_ONLY, ControlAccess.CONTROLS])
def test_idle_cook_replies_stay_fresh_without_settings_or_capabilities(delay, access):
    # The first reading let an immediate change through, but later readings
    # fell 20 to 40 seconds apart, even on a receiver answering within a second.
    hub = SlowHub(delay)
    hub.ignored = {0x07, 0x0E}
    reports = []
    report = hub.report

    def record():
        reports.append(asyncio.get_running_loop().time())
        report()

    hub.report = record

    async def scenario(session):
        worker = asyncio.create_task(hub.work())
        await asyncio.sleep(260)
        assert len(reports) >= 24
        assert max(b - a for a, b in pairwise(reports)) < socket.HUB_SILENCE_LIMIT
        assert max(b - a for a, b in pairwise(reports[3:])) == pytest.approx(10)
        assert not session.receive_timeouts
        assert session.cook_commands_ready
        assert hub.reads.count(0x07) >= 5
        assert (hub.reads.count(0x0E) > 1) == (access is ControlAccess.CONTROLS)
        assert not hub.commands
        if access is ControlAccess.CONTROLS:
            await session.controls.async_start_timer(0, 7)
            assert kinds(hub) == [2]
        await hub.verify_delivery()
        worker.cancel()

    simulate(hub, scenario, access=access)


@pytest.mark.parametrize(
    ("delay", "interval", "first", "ignored", "access", "known", "expired"),
    [
        (20, 10, 1, {0x07, 0x0E}, ControlAccess.CONTROLS, False, 0),
        (20, 30, 2, {0x07, 0x0E}, ControlAccess.READ_ONLY, False, 5),
        # Moving one poll earlier must not also advance the next one.
        (19, 27.5, 5, {0x0E}, ControlAccess.READ_ONLY, True, 0),
        (18.523, 40.879, 0.018, {0x0E}, ControlAccess.READ_ONLY, True, 5),
        (19.53, 29.376, 5.962, set(), ControlAccess.CONTROLS, True, 0),
        (14.829, 42.941, 10.996, {0x07}, ControlAccess.READ_ONLY, False, 6),
        (13.974, 14.763, 10.277, {0x07, 0x0E}, ControlAccess.READ_ONLY, False, 0),
    ],
)
def test_pushes_during_subscription_cannot_hide_an_inbox_still_draining(
    delay, interval, first, ignored, access, known, expired
):
    # Start independent reports with the first send. Some arrive during
    # subscription. Others look like quick replies to successive cook reads.
    hub = SlowHub(delay)
    hub.ignored = ignored
    send = hub.send

    async def send_with_pushes(data):
        if not hub.issued:
            hub.push_reports(interval, first)
        await send(data)

    hub.send = send_with_pushes

    async def scenario(_session):
        worker = asyncio.create_task(hub.work())
        await asyncio.sleep(300)
        assert hub.reads.count(0x07) >= 4
        assert not hub.commands
        await hub.verify_delivery()
        worker.cancel()

    simulate(hub, scenario, known=known, access=access, errors=[SILENCE_ERROR] * expired)


@pytest.mark.parametrize(
    ("delay", "missed", "push", "turn", "expired"),
    [
        (0.2, {1}, None, 10, 1),
        (0.2, {6}, None, 10, 2),
        (1, {3, 4}, None, 10, 3),
        (4, {6}, None, 10, 2),
        (6, set(), None, 20, 4),
        (20, {1, 2}, (11, 0.2), None, 0),
        (20, {1, 2}, (11, 11), None, 0),
        (20, {1, 2}, (14.5, 3), None, 0),
        (20, {1, 2}, (29.5, 11), None, 0),
    ],
)
def test_cook_only_polling_recovers_without_chasing_periodic_pushes(
    delay, missed, push, turn, expired
):
    # Drop replies, never requests. The worker must process the complete
    # prefix in order, even if pushes happen to arrive just after each poll.
    hub = SlowHub(delay)
    hub.ignored = {0x07, 0x0E}
    reads = []
    process = hub.process
    send = hub.send

    async def start(data):
        if push and not hub.issued:
            hub.push_reports(*push)
        await send(data)

    def answer(data):
        if socket.decode_routed_message(data).type_value == 0x05:
            reads.append(asyncio.get_running_loop().time())
            if len(reads) in missed:
                return
        process(data)

    hub.send = start
    hub.process = answer

    async def scenario(_session):
        worker = asyncio.create_task(hub.work())
        await asyncio.sleep(300)
        assert hub.reads.count(0x07) >= 7
        assert len(reads) > max(missed, default=0)
        if turn is not None:
            assert [b - a for a, b in pairwise(reads[-6:])] == pytest.approx([turn] * 5)
        assert not hub.commands
        await hub.verify_delivery()
        worker.cancel()

    simulate(hub, scenario, access=ControlAccess.READ_ONLY, errors=[SILENCE_ERROR] * expired)


def test_one_lost_cook_reply_cannot_leave_the_next_good_reading_on_a_twenty_second_turn():
    hub = SlowHub(0.2)
    process = hub.process
    missed = []

    def answer(data):
        if socket.decode_routed_message(data).type_value == 0x05 and not missed:
            missed.append(data)
        else:
            process(data)

    async def scenario(session):
        worker = asyncio.create_task(hub.work())
        await asyncio.sleep(104)
        hub.delay = 4
        hub.process = answer
        # A poll is lost and the previous reading really does expire.
        # After the next cook reply the inbox is empty. Previously the next
        # poll went out after the 15-second silence window closed.
        await asyncio.sleep(56)
        assert len(missed) == 1
        assert session.cook_commands_ready
        await session.controls.async_start_timer(0, 7)
        assert kinds(hub) == [2]
        await hub.verify_delivery()
        worker.cancel()

    simulate(hub, scenario, known=True, errors=[SILENCE_ERROR])


@pytest.mark.parametrize("delay", [0.8, 1, 2, 4, 5, 6, 7, 8, 9, 9.5, 10, 12])
def test_recovered_receiver_keeps_readings_fresh_after_a_stall(delay):
    hub = SlowHub(19.5)
    answered = []
    process = hub.process

    def record(data):
        process(data)
        if socket.decode_routed_message(data).type_value == 0x05:
            answered.append(asyncio.get_running_loop().time())

    hub.process = record

    async def scenario(session):
        worker = asyncio.create_task(hub.work())
        await asyncio.sleep(120)
        hub.delay = delay
        # Let queued work finish. Check freshness independently of warnings
        # already emitted while the device really was stalled.
        await asyncio.sleep(70)
        answered.clear()
        await asyncio.sleep(30)
        for _ in range(210):
            await asyncio.sleep(1)
            assert session.cook_commands_ready
        assert len(answered) >= 10
        assert max(b - a for a, b in pairwise(answered)) < socket.CLOUD_READING_MAX_AGE
        assert session.cook_commands_ready
        await hub.verify_delivery()
        worker.cancel()

    simulate(hub, scenario, known=True, errors=[SILENCE_ERROR] * (5 if delay == 12 else 4))


@pytest.mark.parametrize("delay", [1, 7, 11])
def test_idle_target_reads_resume_after_a_late_check(delay):
    hub = SlowHub(1)

    async def scenario(session):
        worker = asyncio.create_task(hub.work())
        await asyncio.sleep(30)
        hub.delay = delay
        session._pacing.draining = session._pacing.checking_recovery = True
        session._pacing.congested = True
        session._pacing.interval = 12
        hub.probes[0].update(state=ACTIVE, plan=1)
        await asyncio.sleep(120)
        assert 0x0B in [socket.decode_routed_message(data).type_value for data in hub.processed]
        await hub.verify_delivery()
        worker.cancel()

    simulate(hub, scenario, known=True)


@pytest.mark.parametrize("delay", [1, 6, 9])
@pytest.mark.parametrize("valid", [True, False])
def test_probe_reply_between_cook_polls_counts_as_activity_only_when_it_matches(delay, valid):
    hub = SlowHub(19.5)
    answered = asyncio.Event()
    process = hub.process

    def record(data):
        process(data)
        if socket.decode_routed_message(data).type_value == 0x0B:
            answered.set()

    hub.process = record

    async def scenario(session):
        worker = asyncio.create_task(hub.work())
        await asyncio.sleep(120)
        # Keep shared turns until the probe appears. A fast receiver
        # would otherwise have resumed independent cook and settings reads.
        hub.delay = max(delay, socket.SLOW_READ_INTERVAL)
        await asyncio.sleep(150)
        hub.delay = delay
        await asyncio.sleep(10)
        hub.probes[0].update(state=ACTIVE, program=PROGRAM_ID, plan=1)
        frame = program_frame(slot=0, plan=1 if valid else 2, steps=[(2, [(3, 600)], 2)])
        hub.plans[0] = (frame[2:19], frame[19:])
        await asyncio.wait_for(answered.wait(), 100)
        # The program arrives between two cook polls. Six seconds later
        # the cook is 16 seconds old, still inside the freshness limit.
        last_cook = session._last_report_at
        await asyncio.sleep(6)
        assert session._last_report_at == last_cook
        assert session.cook_commands_ready is valid
        assert session._probe_targets.read_counts["matched"] == int(valid)
        await hub.verify_delivery()
        worker.cancel()

    simulate(hub, scenario, known=True, errors=[SILENCE_ERROR] * 4)


@pytest.mark.parametrize(
    ("delay", "error"),
    [
        (10, tlv(0, b"\x01")),
        (11, tlv(0, b"\x01")),
        (12, tlv(0, b"\x01")),
        (11, tlv(0, b"\x01") + b"\xff"),
        (11, tlv(0, b"\x01") * 2),
        (11, tlv(0, b"\x01\x02")),
        (11, tlv(1, b"version")),
    ],
)
def test_refused_probe_poll_does_not_restore_a_stale_schedule(delay, error):
    hub = SlowHub(19.5)
    reports = []
    process = hub.process

    def record(data):
        kind = socket.decode_routed_message(data).type_value
        if kind == 0x0B:
            hub.push(0x87, error)
            return
        if kind == 0x05:
            reports.append(asyncio.get_running_loop().time())
        process(data)

    hub.process = record

    async def scenario(session):
        worker = asyncio.create_task(hub.work())
        await asyncio.sleep(120)
        hub.delay = delay
        await asyncio.sleep(160)
        hub.probes[0].update(state=ACTIVE, plan=1)
        reports.clear()
        unavailable = []
        for _ in range(220):
            await asyncio.sleep(1)
            if not session.cook_commands_ready:
                unavailable.append(asyncio.get_running_loop().time())
        counts = session.program_read_counts
        assert counts["refused"] >= 2 and counts["matched"] == 0
        assert session.target_unreadable(0)
        assert len(reports) >= 8
        assert max(b - a for a, b in pairwise(reports)) < socket.CLOUD_READING_MAX_AGE
        assert bool(unavailable) == (error != tlv(0, b"\x01"))
        await hub.verify_delivery()
        worker.cancel()

    simulate(hub, scenario, known=True, errors=[SILENCE_ERROR] * (4 if delay == 10 else 5))


@pytest.mark.parametrize(
    ("operation", "delay", "start", "interval", "offset", "slowdown", "expired"),
    [
        # The previous capability reply can arrive on the same tick as a retry.
        ("light", 10, 70, 10, 0.32, False, 1),
        # The check sees independent pushes while an earlier read is still queued.
        ("probe", 10, 80, 5, 0.32, False, 1),
        ("timer", 10, 70, 10, 0.32, False, 1),
        ("probe", 10, 70, 10, 0.32, False, 1),
        ("probe", 8.4, 32, 10, 0.32, False, 0),
        ("setting", 8.4, 41, 0, 0, False, 1),
        # A worker slows just before the change. The other reports keep coming.
        # The settings read needed after this toggle must get a turn.
        ("light", 7, 70, 0, 0, True, 0),
        ("light", 10.2, 32, 10, 0.32, True, 0),
        ("timer", 10.2, 32, 1.25, 0.32, True, 0),
        ("probe", 11, 59, 1.25, 0.32, True, 0),
        ("probe", 3.843, 48.42, 1.41, 2.67, True, 0),
        ("probe", 8.24, 66.53, 0.56, 1.77, True, 0),
        ("setting", 8.4, 59, 0, 0, True, 1),
    ],
)
def test_a_change_shares_the_inbox_with_earlier_reads(
    operation, delay, start, interval, offset, slowdown, expired
):
    hub = SlowHub(0.2 if slowdown else delay)
    hub.capabilities = capabilities()
    hub.mode = GRILL_MODE

    async def scenario(session):
        worker = asyncio.create_task(hub.work())
        if slowdown:
            asyncio.get_running_loop().call_later(start - 1, setattr, hub, "delay", delay)
        await asyncio.sleep(start)
        if interval:
            hub.push_reports(interval, offset)
        controls = session.controls
        if operation == "light":
            await controls.async_toggle_light()
            assert hub.commands == [(0x09, b"\x17\x01\x01")]
        elif operation == "timer":
            await controls.async_start_timer(0, 7)
            assert kinds(hub) == [0x02]
        elif operation == "probe":
            await controls.async_set_probe_target(0, 60)
            assert session.program_read_counts["matched"] == 1
            assert kinds(hub) == [0x04, 0x01]
        else:
            await controls.async_set_display_name("Patio")
            assert hub.settings[7] == b"Patio"
            assert kinds(hub) == [0x09]
        assert controls.confirmed_changes == 1
        await hub.verify_delivery()
        worker.cancel()

    simulate(hub, scenario, known=True, errors=[SILENCE_ERROR] * expired, **GRILL)


@pytest.mark.parametrize(
    ("delay", "start", "push", "offset", "sent", "expired"),
    [
        (13, 70, 0, 0, False, 2),  # A missing answer cannot flood later idle polls.
        (16, 41, 5, 0.32, False, 0),
        (16, 59, 5, 0.32, True, 0),
        (15.467, 132.26, 2.96, 1.54, True, 0),
    ],
)
def test_a_missed_deadline_never_loses_or_replays_a_message(
    delay, start, push, offset, sent, expired
):
    hub = SlowHub(0.2)

    async def scenario(session):
        worker = asyncio.create_task(hub.work())
        loop = asyncio.get_running_loop()
        loop.call_later(start - 1, setattr, hub, "delay", delay)
        await asyncio.sleep(start)
        if push:
            hub.push_reports(push, offset)
        started = loop.time()
        await refused(
            session.controls.async_start_timer(0, 7),
            "not_confirmed" if sent else "not_taking_requests",
        )
        if not sent:
            assert loop.time() - started == pytest.approx(25)
        assert session.controls.confirmed_changes == 0
        await hub.verify_delivery()
        assert kinds(hub) == ([0x02] if sent else [])
        worker.cancel()

    simulate(hub, scenario, known=True, errors=[SILENCE_ERROR] * expired)


@pytest.mark.parametrize("reserve_turn", [False, True])
def test_a_late_answer_before_the_new_question_cannot_authorize_a_change(reserve_turn):
    hub = SimulatedHub()

    async def scenario(session):
        hub.ignored = {0x0E, 0x07}
        if reserve_turn:
            await session.async_request_settings_report()
            await session._async_send(0x07)
        await session._async_send(0x0E)
        if reserve_turn:
            session._pacing.defer(6)
        loop = asyncio.get_running_loop()
        started = loop.time()
        # This answers the earlier question while the new one waits to be sent.
        loop.call_later(0.1, hub.push, 0x88, hub.capabilities)
        await refused(session.controls.async_start_timer(0, 7), "not_taking_requests")
        assert loop.time() - started == pytest.approx(25)
        assert kinds(hub) == []

    simulate(hub, scenario, known=True)


@pytest.mark.parametrize("answered", [True, False])
def test_a_reserved_retry_yields_to_the_first_answer(answered):
    hub = SimulatedHub()

    async def scenario(session):
        hub.ignored = {0x0E}
        loop = asyncio.get_running_loop()
        started = loop.time()
        questions = []
        send = hub.send

        async def record(data):
            if socket.decode_routed_message(data).type_value == 0x0E:
                questions.append(loop.time() - started)
            await send(data)

        hub.send = record
        if answered:
            loop.call_later(11.5, hub.push, 0x88, hub.capabilities)
        with patch.object(type(session._pacing), "send_at", started + 13):
            async with session.controls._change_slot(), session.extra_status_reads():
                assert await session.async_takes_requests() is answered
        assert loop.time() - started == pytest.approx(11.5 if answered else 25)
        assert questions == pytest.approx([0] if answered else [0, 13, 23])

    simulate(hub, scenario, known=True)


@pytest.mark.parametrize("end", ["answer", "disconnect", "cancel"])
def test_a_deferred_settings_read_cannot_outlive_its_wait(end):
    hub = SimulatedHub()

    async def scenario(session):
        loop = asyncio.get_running_loop()
        initial = hub.reads.count(0x07)
        async with session.controls._change_slot():
            with patch.object(type(session._pacing), "read_at", loop.time() + 2):
                async with session.extra_status_reads():
                    await session.async_request_settings_report()
                    assert session._pacing.settings_waiting
                    if end == "answer":
                        hub.push(0x83, tlv(7, b"Patio"))
                        await asyncio.sleep(0.1)
                        assert not session._pacing.settings_waiting
                    elif end == "disconnect":
                        session._forget_questions()
                        assert not session._pacing.settings_waiting
                await asyncio.sleep(3)
        assert hub.reads.count(0x07) == initial

    simulate(hub, scenario, known=True)
