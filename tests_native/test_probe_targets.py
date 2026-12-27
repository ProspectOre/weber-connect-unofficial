"""OEM-derived program fixtures and stale-target regression tests."""

import struct
from itertools import pairwise

import pytest

from custom_components.weber_connect.probe_targets import ProbeTargets
from custom_components.weber_connect.programs import (
    ProbeTarget,
    ProgramDecodeError,
    parse_probe_program,
)
from custom_components.weber_connect.saber_frames import parse_probe_session_status_tlv

PROGRAM_ID = bytes.fromhex("00112233445566778899aabbccddeeff")


def program_frame(version=10, *, slot=2, plan=0, steps=None, prompts=False):
    """Synthetic OEM wire layout, independent of the production encoder."""
    count = "H" if version >= 11 else "B"
    if steps is None:
        steps = [(0, [(3, 500)], 2), (1, [(9, 400), (3, 600)], 1)]
    data = bytes([1, slot]) + PROGRAM_ID + struct.pack("<I" if version >= 11 else "<B", plan)
    data += b"\x04Test\x00" + struct.pack("<" + count, len(steps))
    for step, triggers, requirement in steps:
        data += struct.pack("<" + count + "IhB", step, 120000, -32768, len(triggers))
        data += b"".join(struct.pack("<iB", value, kind) for kind, value in triggers)
        data += bytes([requirement]) + (b"\x01" if version >= 10 else b"")
    data += struct.pack("<" + count, int(prompts))
    if prompts:
        data += struct.pack("<" + count * 2 + "iB", 1, 0, 1000, 1)
        data += b"\x02Hi\x04Done"
    return data


def probe(**changes):
    return {
        "slot_index": 2,
        "probe_number": 3,
        "session_id": 7,
        "program_id_hex": PROGRAM_ID.hex(),
        "plan_id": 0,
        "step_id": 0,
        "state": "ACTIVE",
        **changes,
    }


@pytest.mark.parametrize("version", [5, 9, 10, 11])
def test_oem_versioned_program_thresholds_and_ranges(version):
    result = parse_probe_program(program_frame(version, prompts=True), version)
    assert (result.slot, result.program_id, result.plan_id) == (2, PROGRAM_ID.hex(), 0)
    assert result.targets == {0: ProbeTarget(50), 1: ProbeTarget(60, 40)}
    if version == 11:
        wide = parse_probe_program(
            program_frame(version, plan=0x12345678, steps=[(1000, [(3, 0)], 2)]), version
        )
        assert wide.plan_id == 0x12345678
        assert wide.targets == {1000: ProbeTarget(0)}


@pytest.mark.parametrize(
    ("triggers", "target"),
    [
        ([], None),
        ([(9, 300)], None),
        ([(2, 500), (225, 500), (0, 0)], None),
        ([(3, -32768)], ProbeTarget(-3276.8)),
        ([(3, 500), (3, 600)], ProbeTarget(50)),
        ([(3, 500), (9, 300), (9, 400)], ProbeTarget(50, 30)),
        ([(3, 500), (9, 600)], None),
        ([(3, 500), (3, 500)], ProbeTarget(50)),
        ([(3, 500), (9, 500)], ProbeTarget(50, 50)),
    ],
)
def test_target_semantics_do_not_invent_a_threshold(triggers, target):
    result = parse_probe_program(program_frame(steps=[(0, triggers, 2)]), 10)
    assert result.targets[0] == target


def test_live_hub_range_alert_uses_prompt_thresholds():
    # Sanitized Connect Hub 2.0.3_7398 response for an OEM 70-100°F alert.
    frame = bytes.fromhex(
        "01020000000000000000000000000000000002095072696d6974697665"
        "0001020000000000800100000000040200020302d3000000090000"
        "040279010000030000"
    )
    result = parse_probe_program(frame, 10)
    assert result.targets == {2: ProbeTarget(37.7, 21.1)}
    assert result.plan_id == 2


@pytest.mark.parametrize("version", [5, 10, 11])
def test_prompt_triggers_belong_only_to_the_referenced_step(version):
    frame = program_frame(version, steps=[(0, [], 2), (1, [(3, 600)], 2)])
    width = 2 if version >= 11 else 1
    count = "H" if version >= 11 else "B"
    frame = frame[:-width] + struct.pack("<" + count, 1)
    frame += struct.pack("<" + count * 2 + "iB", 1, 0, 500, 3) + b"\x00\x00"
    assert parse_probe_program(frame, version).targets == {
        0: ProbeTarget(50),
        1: ProbeTarget(60),
    }
    unknown_step = frame[: -(width + 7)] + struct.pack("<" + count, 3) + frame[-7:]
    assert set(parse_probe_program(unknown_step, version).targets) == {0, 1}


def test_program_decoder_rejects_every_truncated_prefix_and_ignores_extra_data():
    frame = program_frame(11, prompts=True)
    for length in range(len(frame)):
        with pytest.raises(ProgramDecodeError):
            parse_probe_program(frame[:length], 11)
    assert parse_probe_program(frame + b"\x00", 11) == parse_probe_program(frame, 11)


@pytest.mark.parametrize("version", [0, 4])
def test_program_decoder_rejects_unknown_version(version):
    with pytest.raises(ProgramDecodeError, match="format"):
        parse_probe_program(program_frame(), version)


def test_program_decoder_accepts_what_the_weber_app_accepts():
    frame = program_frame()
    expected = parse_probe_program(frame, 10)
    assert parse_probe_program(frame[:20] + b"\xff" + frame[21:], 10) == expected
    repeated = program_frame(steps=[(0, [(3, 500)], 0), (0, [(3, 600)], 7)])
    assert parse_probe_program(repeated, 10).targets == {0: ProbeTarget(50)}
    assert parse_probe_program(program_frame(12), 12) == parse_probe_program(program_frame(11), 11)


def test_program_decoder_rejects_wrong_sessions_and_counts():
    frame = program_frame()
    for bad in [b"\x02" + frame[1:], frame[:1] + b"\x10" + frame[2:]]:
        with pytest.raises(ProgramDecodeError, match="supported probe"):
            parse_probe_program(bad, 10)
    wide = program_frame(11, steps=[])
    with pytest.raises(ProgramDecodeError, match="steps"):
        parse_probe_program(wide[:28] + b"\xff\xff" + wide[30:], 11)
    with pytest.raises(ProgramDecodeError, match="prompts"):
        parse_probe_program(wide[:-2] + b"\xff\xff", 11)
    with pytest.raises(ProgramDecodeError, match="format"):
        parse_probe_program(b"\x00" * 65534, 10)


def poll(cache, rows, now, version=10, boot_count=None):
    """Handle one cook report and return the slot that is asked about."""

    cache.apply(rows, version, boot_count)
    return cache.next_read(now)


def target(row):
    return row["target_temperature_c"]


def test_a_target_is_read_once_and_kept_for_the_whole_cook():
    cache = ProbeTargets()
    row = probe(program_id_hex=PROGRAM_ID.hex(":"))
    assert poll(cache, [row], 0) == 2
    assert target(row) is None
    assert poll(cache, [row], 1) is None
    assert cache.read_pending
    assert cache.receive(program_frame(), 10, 1) == 1
    assert not cache.read_pending
    assert poll(cache, [row], 2) is None
    assert target(row) == 50
    row["step_id"] = 1
    poll(cache, [row], 3)
    assert target(row) is None
    assert (row["target_lower_temperature_c"], row["target_upper_temperature_c"]) == (40, 60)
    row["step_id"] = 2
    poll(cache, [row], 4)
    assert row["target_lower_temperature_c"] is row["target_upper_temperature_c"] is None
    # An occasional second look also finds a program changed under the same IDs.
    assert poll(cache, [row], 60) is None
    assert poll(cache, [row], 61) == 2
    cache.receive(program_frame(steps=[(2, [(9, 500), (3, 500)], 2)]), 10, 62)
    poll(cache, [row], 63)
    assert target(row) == 50


@pytest.mark.parametrize(
    "answer",
    [
        None,
        "refused",
        b"short",
        program_frame(plan=1),
        program_frame()[:2] + b"\xff" * 16 + program_frame()[18:],
    ],
)
def test_no_failure_can_take_away_a_target_that_was_read(answer):
    cache = ProbeTargets()
    row = probe()
    poll(cache, [row], 0)
    cache.receive(program_frame(), 10, 1)
    now = 301
    for _ in range(20):
        assert poll(cache, [row], now) == 2
        if answer == "refused":
            assert cache.refused(now)
        elif answer is not None:
            cache.receive(answer, 10, now)
        now += 330
        cache.apply([row], 10, None)
        assert target(row) == 50
    assert cache.unreadable(2)


@pytest.mark.parametrize(
    "change",
    [
        {"slot_index": True},
        {"slot_index": 16},
        {"slot_index": -1},
        {"session_id": None},
        {"plan_id": None},
        {"step_id": None},
        {"state": "PROBED"},
        {"program_id_hex": None},
        {"program_id_hex": "1"},
        {"program_id_hex": "g" * 32},
    ],
)
def test_a_probe_without_a_usable_session_is_not_read(change):
    cache = ProbeTargets()
    row = probe(**change, target_temperature_c=50)
    assert poll(cache, [row], 0) is None
    assert target(row) is None


def test_oem_manual_alert_uses_zero_uuid_with_active_session_identity():
    # Connect Hub firmware 2.0.3_7398 reports an all-zero UUID for manual alerts.
    cache = ProbeTargets()
    row = probe(program_id_hex=bytes(16).hex(":"), step_id=2, state="ACTIVE_FIXED")
    assert poll(cache, [row], 0) == 2
    frame = program_frame(steps=[(2, [(3, 489)], 2)])
    cache.receive(frame[:2] + bytes(16) + frame[18:], 10, 1)
    poll(cache, [row], 2)
    assert target(row) == 48.9
    row["state"] = "PROBED"
    assert poll(cache, [row], 3) is None
    assert target(row) is None


def test_old_versions_and_duplicate_slots_are_ignored():
    cache = ProbeTargets()
    assert poll(cache, [probe()], 0, version=4) is None
    first, second = probe(), probe(session_id=9)
    assert poll(cache, [first, second], 0) == 2
    cache.receive(program_frame(11), 11, 1)  # The reply says how to read itself.
    poll(cache, [first, second], 2)
    assert (target(first), target(second)) == (50, None)


def test_unseen_changes_forget_every_target():
    cache = ProbeTargets()
    row = probe()
    poll(cache, [row], 0, boot_count=1)
    cache.receive(program_frame(), 10, 1)
    for boot_count in (1, None, 1):
        assert poll(cache, [row], 2, boot_count=boot_count) is None
        assert target(row) == 50
    # A restarted device can reuse every ID for another cook.
    assert poll(cache, [row], 3, boot_count=2) == 2
    assert target(row) is None
    cache.receive(program_frame(), 10, 4)
    cache.clear()  # The connection was replaced.
    assert poll(cache, [row], 5, boot_count=2) == 2
    assert target(row) is None


def test_probes_are_read_one_at_a_time_and_a_failure_does_not_hold_up_the_next():
    cache = ProbeTargets()
    rows = [probe(slot_index=slot) for slot in range(3)]
    assert poll(cache, rows, 0) == 0
    assert poll(cache, rows, 1) is None
    assert cache.refused(1)
    assert not cache.refused(1)  # A second error is about something else.
    assert cache.next_read(1) == 1
    cache.receive(b"unreadable", 10, 2)
    assert cache.next_read(2) == 2
    cache.receive(program_frame(slot=2), 10, 3)
    assert cache.next_read(3) is None
    poll(cache, rows, 4)
    assert [target(row) for row in rows] == [None, None, 50]
    assert [cache.unreadable(slot) for slot in range(4)] == [True, True, False, False]
    assert cache.next_read(30) == 0


def test_an_error_that_was_not_about_the_read_does_not_lose_its_reply():
    cache = ProbeTargets()
    rows = [probe(slot_index=1), probe()]
    assert poll(cache, rows, 0) == 1
    assert cache.refused(1)
    assert cache.next_read(1) == 2
    cache.receive(program_frame(slot=1, plan=5), 10, 2)
    # An earlier slot can still be updated, but cannot time the pending read.
    assert cache.receive(program_frame(slot=1), 10, 2) is None
    assert cache.read_pending
    assert not cache.unreadable(1)
    assert cache.next_read(2) is None  # The other read is still open.
    poll(cache, rows, 3)
    assert [target(row) for row in rows] == [50, None]
    assert not cache.refused(31)  # Its window is over.


def test_unrequested_expired_and_repeated_replies_do_not_replace_targets():
    cache = ProbeTargets()
    row = probe()
    cache.receive(b"short", 10, 0)
    cache.receive(program_frame(), 10, 0)
    assert poll(cache, [row], 0) == 2
    cache.receive(program_frame(slot=1), 10, 1)
    cache.receive(program_frame(), 10, 30)
    cache.apply([row], 10, None)
    assert target(row) is None
    assert cache.next_read(30) == 2
    cache.receive(program_frame(), 10, 31)
    cache.receive(program_frame(steps=[(0, [(3, 900)], 2)]), 10, 32)
    poll(cache, [row], 33)
    assert target(row) == 50
    assert cache.read_counts == {
        "requested": 2,
        "matched": 1,
        "mismatched": 0,
        "late": 4,
        "unreadable": 1,
        "unanswered": 1,
        "refused": 0,
    }


def test_modern_zero_ids_override_legacy_fields_and_invalid_widths_do_not_fallback():
    def tlv(tag, data):
        return bytes([tag, len(data)]) + data

    legacy = tlv(4, b"\x03") + tlv(7, b"\x04") + tlv(11, b"\x05")
    modern = tlv(16, bytes(4)) + tlv(17, bytes(2)) + tlv(18, bytes(2)) + tlv(19, b"\x00")
    parsed = parse_probe_session_status_tlv(legacy + modern)
    assert [parsed[key] for key in ["plan_id", "step_id", "prompt_id", "probe_type_value"]] == [
        0
    ] * 4
    invalid = parse_probe_session_status_tlv(legacy + tlv(16, b"\x01"))
    assert invalid["plan_id"] is None
    assert invalid["probe_type_value"] == 1
    malformed_type = parse_probe_session_status_tlv(legacy + tlv(19, b"\x01\x00"))
    assert malformed_type["probe_type_value"] is None
    malformed_event = parse_probe_session_status_tlv(tlv(13, b"\x01"))
    assert malformed_event["active_events"] == [None]


@pytest.mark.parametrize("transition", ["replace", "disappear", "reuse_all_ids"])
def test_a_reply_for_an_ended_session_is_never_used_for_the_next(transition):
    cache = ProbeTargets()
    assert poll(cache, [probe()], 0) == 2
    if transition != "replace":
        assert poll(cache, [], 1) is None
    replacement = probe(session_id=7 if transition == "reuse_all_ids" else 8)
    assert poll(cache, [replacement], 2) is None
    cache.receive(program_frame(), 10, 3)
    assert poll(cache, [replacement], 4) == 2
    assert target(replacement) is None
    cache.receive(program_frame(steps=[(0, [(3, 600)], 2)]), 10, 5)
    poll(cache, [replacement], 6)
    assert target(replacement) == 60


def test_a_finished_cook_keeps_the_target_of_its_last_step():
    cache = ProbeTargets()
    row = probe(state="COMPLETE", step_id=9)
    assert poll(cache, [row], 0) == 2
    cache.receive(program_frame(), 10, 1)
    poll(cache, [row], 2)
    assert (row["target_lower_temperature_c"], row["target_upper_temperature_c"]) == (40, 60)
    row.update(state="ACTIVE")
    poll(cache, [row], 3)
    assert row["target_upper_temperature_c"] is None


@pytest.mark.parametrize("after", [[], [probe(state="PROBED")], [probe(session_id=8)]])
def test_a_failed_read_does_not_outlive_its_session(after):
    cache = ProbeTargets()
    assert poll(cache, [probe()], 0) == 2
    assert cache.refused(1)
    assert cache.unreadable(2)
    # The refusal may have been for something else, so the reply can still come.
    assert poll(cache, after, 2) is None
    assert not cache.unreadable(2)
    cache.receive(program_frame(steps=[(0, [(3, 900)], 2)]), 10, 3)
    due = poll(cache, after, 4)
    assert all(target(row) is None for row in after)
    assert due == (2 if after and after[0]["state"] == "ACTIVE" else None)


def test_only_new_sessions_are_read_during_a_change():
    cache = ProbeTargets()
    assert poll(cache, [probe()], 0) == 2
    assert cache.refused(1)
    rows = [probe(), probe(slot_index=1)]
    cache.apply(rows, 10, None)
    assert cache.next_read(100, first_only=True) == 1
    cache.receive(program_frame(slot=1), 10, 101)
    assert cache.next_read(500, first_only=True) is None
    assert cache.next_read(500) == 2


@pytest.mark.parametrize("answer", [None, "refused", b"unreadable"])
def test_every_failure_is_retried_more_slowly_and_recovers(answer):
    cache = ProbeTargets()
    asked = []
    for now in range(0, 2000, 5):
        if poll(cache, [probe()], now) is not None:
            asked.append(now)
            if answer == "refused":
                assert cache.refused(now)
            elif answer is not None:
                cache.receive(answer, 10, now)
    gaps = [later - earlier for earlier, later in pairwise(asked)]
    assert gaps[:6] == [30, 60, 120, 240, 300, 300]
    row = probe()
    assert poll(cache, [row], asked[-1] + 300) == 2
    cache.receive(program_frame(), 10, asked[-1] + 301)
    poll(cache, [row], asked[-1] + 302)
    assert target(row) == 50 and not cache.unreadable(2)
