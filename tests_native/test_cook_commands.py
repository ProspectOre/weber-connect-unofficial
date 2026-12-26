"""Exact bytes of the only cook commands the integration can send."""

import pytest

from custom_components.weber_connect.capabilities import (
    ReportedControls,
    TemperatureLimits,
    parse_probe_limits,
    parse_reported_controls,
)
from custom_components.weber_connect.cook_commands import (
    BurnerSetting,
    RemoveProbeTarget,
    ResetTimer,
    SendProbeTarget,
    SetBurners,
    SetDisplayContent,
    SetDisplayName,
    SetGrillTemperature,
    SetTemperatureUnit,
    ShutDown,
    StartProbeTarget,
    StartTimer,
    ToggleLight,
    burner_intensity,
    encode_cook_command,
)
from custom_components.weber_connect.programs import ProbeTarget, parse_probe_program
from custom_components.weber_connect.saber_frames import _idealized_level
from tests_native.test_cloud_socket import tlv

ZERO = "00" * 16
# Connect Hub 2.0.3_7398 returned this for a 120 °F target set in the Weber app.
HUB_TARGET_REPLY = "0102" + ZERO + "00095072696d697469766500010200000000008001e801000003020000"


def test_target_plan_matches_the_plan_a_real_hub_returned():
    kind, payload = encode_cook_command(SendProbeTarget(2, 1, 488), 10)
    assert kind == 0x04
    assert payload.hex() == ZERO + "01" + "000102" + HUB_TARGET_REPLY[4 + 32 + 2 :]


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        (9, ZERO + "07000103" + "095072696d697469766500010200000000008001e801000003" + "0200"),
        (
            11,
            ZERO
            + "07000000000103"
            + "095072696d6974697665000100020000000000008001e801000003"
            + "02000000",
        ),
    ],
)
def test_target_plan_layout_changes_with_the_message_version(version, expected):
    assert encode_cook_command(SendProbeTarget(3, 7, 488), version)[1].hex() == expected


@pytest.mark.parametrize("version", [5, 9, 10, 11])
def test_target_plan_reads_back_as_the_same_target(version):
    _, payload = encode_cook_command(SendProbeTarget(3, 7, 625), version)
    identity = 16 + (4 if version >= 11 else 1)
    program = parse_probe_program(
        b"\x01\x03" + payload[:identity] + payload[identity + 3 :], version
    )
    assert (program.slot, program.program_id, program.plan_id) == (3, ZERO, 7)
    assert program.targets == {2: ProbeTarget(62.5)}


@pytest.mark.parametrize(
    ("command", "version", "kind", "expected"),
    [
        (StartTimer(0, 5), 10, 0x02, "0001e0930400"),
        (StartTimer(3, 1440), 11, 0x02, "0301005c2605"),
        (ResetTimer(1), 10, 0x02, "010200000000"),
        (StartProbeTarget(2, 9, target_dc=600), 10, 0x01, ZERO + "09020102"),
        (RemoveProbeTarget(2, 0), 5, 0x01, ZERO + "00040102"),
        (SetTemperatureUnit(False), 10, 0x09, "060100"),
        (SetTemperatureUnit(True), 11, 0x09, "060101"),
        (SetDisplayName("Café"), 10, 0x09, "0705436166c3a9"),
        (SetDisplayName("x" * 248), 11, 0x09, "07f8" + "78" * 248),
        (ShutDown(), 7, 0x0C, "000080"),
        (ShutDown(), 10, 0x0C, "000080"),
        (ShutDown(), 11, 0x0C, "010100"),
        (SetDisplayContent(2), 10, 0x09, "160102"),
        (ToggleLight(), 10, 0x09, "170101"),
        (SetGrillTemperature(1767), 7, 0x0C, "01e706"),
        (SetGrillTemperature(1767), 11, 0x0C, "0101010202e706"),
        (
            SetBurners(
                (BurnerSetting(0, True, 255, True), BurnerSetting(1, False, 0, False)),
                chosen_index=0,
                chosen_level=6,
            ),
            11,
            0x0C,
            "010107" + "040c0101000201020301ff040101" + "040c010101020101030100040100",
        ),
        (
            StartProbeTarget(2, 9, target_dc=600),
            11,
            0x01,
            "0101020201010301020410" + ZERO + "050409000000",
        ),
        (
            RemoveProbeTarget(2, 0x12345678),
            11,
            0x01,
            "0101040201010301020410" + ZERO + "050478563412",
        ),
    ],
)
def test_timer_session_and_setting_commands_have_exact_bytes(command, version, kind, expected):
    actual_kind, payload = encode_cook_command(command, version)
    assert (actual_kind, payload.hex()) == (kind, expected)


@pytest.mark.parametrize(
    ("command", "version"),
    [
        (StartTimer(4, 5), 10),
        (StartTimer(-1, 5), 10),
        (StartTimer(0, 0), 10),
        (StartTimer(0, 1441), 10),
        (StartTimer(0, 5.0), 10),
        (StartTimer(True, 5), 10),
        (ResetTimer(4), 10),
        (SendProbeTarget(16, 1, 500), 10),
        (SendProbeTarget(0, 0, 500), 10),
        (SendProbeTarget(0, 256, 500), 11),
        (SendProbeTarget(0, 1, -1), 10),
        (SendProbeTarget(0, 1, 3001), 10),
        (StartProbeTarget(16, 1, target_dc=600), 10),
        (StartProbeTarget(0, 256, target_dc=600), 11),
        (RemoveProbeTarget(16, 1), 10),
        (RemoveProbeTarget(0, 256), 10),
        (RemoveProbeTarget(0, 2**32), 11),
        (StartTimer(0, 5), 4),
        (StartTimer(0, 5), 12),
        (StartTimer(0, 5), True),
        (SetTemperatureUnit(1), 10),
        (SetDisplayName(""), 10),
        (SetDisplayName(" Hub"), 10),
        (SetDisplayName("Hub\n2"), 10),
        (SetDisplayName("\ud800"), 10),
        (SetDisplayName("é" * 125), 10),
        (SetDisplayName(b"Hub"), 10),
        (ShutDown(), 6),
        (SetDisplayContent(0), 10),
        (SetDisplayContent(4), 10),
        (SetDisplayContent(1), 9),
        (SetGrillTemperature(599), 11),
        (SetGrillTemperature(3161), 11),
        (SetGrillTemperature(1767), 6),
        (SetBurners((), chosen_index=0, chosen_level=6), 11),
        (SetBurners((BurnerSetting(0, True, 9, False),), chosen_index=0, chosen_level=6), 10),
        (SetBurners((BurnerSetting(0, True, 9, False),) * 17, chosen_index=0, chosen_level=6), 11),
        (SetBurners((BurnerSetting(16, True, 9, False),), chosen_index=0, chosen_level=6), 11),
        (SetBurners((BurnerSetting(0, True, 256, False),), chosen_index=0, chosen_level=6), 11),
        (SetBurners((BurnerSetting(0, False, 1, False),), chosen_index=0, chosen_level=6), 11),
        (SetBurners((BurnerSetting(0, 1, 9, False),), chosen_index=0, chosen_level=6), 11),
        (SetBurners((BurnerSetting(0, True, 9, 0),), chosen_index=0, chosen_level=6), 11),
        ((0x0C, b"\x01"), 10),
        (b"\x14", 10),
    ],
)
def test_anything_else_is_refused(command, version):
    with pytest.raises(ValueError):
        encode_cook_command(command, version)


def test_every_burner_level_reads_back_as_the_same_level():
    levels = range(1, 11)
    assert [_idealized_level(burner_intensity(level), 10) for level in levels] == list(levels)
    for level in (0, 11):
        with pytest.raises(ValueError):
            burner_intensity(level)


def limit(low, high, identifier=b"\x00", *, tag=13):
    record = tlv(1, low.to_bytes(2, "little", signed=True))
    record += tlv(2, high.to_bytes(2, "little", signed=True))
    return tlv(tag, record + tlv(4, b"\x05") + tlv(5, identifier))


def test_probe_limits_keep_only_usable_records():
    payload = tlv(1, b"\x04") + limit(-100, 990, b"\x02") + limit(100, 900, b"\x03")
    assert parse_probe_limits(payload) == (
        TemperatureLimits(-100, 990, 2),
        TemperatureLimits(100, 900, 3),
    )
    for unclear in (limit(100, 900, b""), b"\x0d"):
        assert parse_probe_limits(payload + unclear) == (TemperatureLimits(0, 0),)
    # A bad record that names its probe leaves the other probes usable.
    kept = parse_probe_limits(payload)
    for named in (limit(500, 500), tlv(13, tlv(1, b"\x01") + tlv(5, b"\x00"))):
        assert parse_probe_limits(payload + named) == (*kept, TemperatureLimits(0, 0, 0))
    assert parse_probe_limits(payload + tlv(13, b"")) == (*kept, TemperatureLimits(0, 0))


def bits(tag, value):
    return tlv(tag, value.to_bytes(8, "little"))


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (b"", ReportedControls()),
        (bits(21, 1 << 2), ReportedControls(shutdown=True)),
        (bits(21, 1 << 15), ReportedControls(display_content=True)),
        (bits(8, 1 << 1), ReportedControls(light=True)),
        (bits(8, 1 << 2), ReportedControls(smart_valves=True)),
        # Every other bit.
        (bits(21, 2**64 - 1 - (1 << 2) - (1 << 15)), ReportedControls()),
        (bits(8, 2**64 - 1 - 0b110), ReportedControls()),
        # Unclear records count as unsupported.
        (tlv(21, b"\x04"), ReportedControls()),
        (bits(21, 1 << 2) * 2, ReportedControls()),
        (bits(21, 1 << 2) + b"\x16", ReportedControls()),
        (
            limit(900, 3000, tag=14) + limit(10, 20),
            ReportedControls(grill_limits=(TemperatureLimits(900, 3000, 0),)),
        ),
    ],
)
def test_optional_controls_need_a_clear_capability(payload, expected):
    assert parse_reported_controls(payload, 11) == expected


def test_a_control_the_message_version_cannot_carry_counts_as_missing():
    payload = bits(8, 0b110) + bits(21, 1 << 2 | 1 << 15) + limit(900, 3000, tag=14)

    def reported(version):
        controls = parse_reported_controls(payload, version)
        assert controls.light
        assert controls.shutdown is bool(controls.grill_limits)
        return controls.shutdown, controls.display_content, controls.smart_valves

    assert [reported(version) for version in (6, 7, 9, 10, 11)] == [
        (False, False, False),
        (True, False, False),
        (True, False, False),
        (True, True, False),
        (True, True, True),
    ]
