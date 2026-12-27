"""Reject ambiguous command evidence in simulated controller reports."""

import pytest

from custom_components.weber_connect.capabilities import (
    ReportedControls,
    TemperatureLimits,
    parse_capabilities,
    parse_probe_limits,
    parse_reported_controls,
)
from custom_components.weber_connect.cook_controls import CookControls, _is_off, main_burners
from custom_components.weber_connect.saber_frames import parse_cook_session_status_payload
from tests_native.test_cloud_socket import tlv
from tests_native.test_cook_controls import capabilities


@pytest.mark.parametrize(
    "payload",
    [
        tlv(3, b"\x01") + tlv(3, b"\x07"),
        tlv(3, b"\x07\x01"),
        tlv(4, tlv(1, b"\x00") + tlv(1, b"\x01")),
        tlv(4, tlv(12, b"\x05\x01")),
        tlv(6, tlv(1, b"\x00") + tlv(1, b"\x01")),
        tlv(7, tlv(7, b"\x00") + tlv(7, b"\x01")),
        tlv(7, tlv(7, b"\x00\x01")),
    ],
)
def test_strict_cook_status_rejects_ambiguous_fields(payload):
    assert not parse_cook_session_status_payload(payload, strict=True)["control_evidence_valid"]


@pytest.mark.parametrize(
    "suffix",
    [
        tlv(2, b"\x01") + tlv(2, b"\x02"),
        tlv(2, b"\x01") + b"\x05\x09\x01",
    ],
)
def test_bad_grill_limits_do_not_grant_control(suffix):
    record = tlv(1, (900).to_bytes(2, "little")) + tlv(2, (3000).to_bytes(2, "little"))
    controls = parse_reported_controls(capabilities(grill_limits=()) + tlv(14, record + suffix), 11)
    assert controls.grill_limits == ()


def test_unknown_flame_is_not_off():
    assert not _is_off({"state": "off", "flame_sensed": None})


def test_missing_burner_inventory_never_authorizes_a_partial_report():
    report = {
        "burners": [
            {
                "index": 0,
                "type_value": 10,
                "state": "on",
                "flame_sensed": True,
                "locked": False,
                "target_intensity_raw": 113,
            }
        ]
    }
    assert main_burners(report, ()) is None
    assert main_burners(report, ((0, 10), (1, 12))) is None
    assert main_burners(report, ((0, 12),)) is None
    assert main_burners(report, ((0, 10),)) == report["burners"]


def test_a_burner_without_levels_must_be_off():
    off = {"index": 0, "type_value": 10, "state": "off", "flame_sensed": False}
    off |= {"locked": False, "target_intensity_raw": 0}
    lit = {**off, "index": 1, "state": "on", "flame_sensed": True, "target_intensity_raw": 113}
    report, inventory = {"burners": [off, lit]}, ((0, 10), (1, 10))
    assert main_burners(report, inventory, frozenset({0})) == [off, lit]
    assert main_burners(report, inventory, frozenset({1})) is None
    for unclear in ({"state": None}, {"flame_sensed": True}, {"flame_sensed": None}):
        assert main_burners({"burners": [off | unclear, lit]}, inventory, frozenset({0})) is None


def test_inventory_cannot_change_type_or_omit_a_burner():
    controls = CookControls(None)  # type: ignore[arg-type]
    controls.reported = ReportedControls(burner_inventory=((0, 10), (1, 12)))
    report = {
        "burners": [
            {
                "index": 0,
                "type_value": 10,
                "state": "on",
                "flame_sensed": True,
                "locked": False,
                "target_intensity_raw": 113,
            },
            {
                "index": 1,
                "type_value": 12,
                "state": "off",
                "flame_sensed": False,
                "locked": False,
                "target_intensity_raw": 0,
            },
        ]
    }
    assert controls.burners_for_report(report) == report["burners"]
    swapped = {"burners": [dict(row) for row in report["burners"]]}
    swapped["burners"][1]["type_value"] = 10
    assert controls.burners_for_report(swapped) is None
    assert controls.burners_for_report({"burners": report["burners"][:1]}) is None
    swapped["burners"][1]["index"] = 0
    assert main_burners(swapped, ((0, 10), (1, 12))) is None
    swapped["burners"][1]["index"] = 1
    swapped["burners"][1]["type_value"] = 5
    assert main_burners(swapped, ((0, 10), (1, 12))) is None


@pytest.mark.parametrize("tag", [6, 7])
def test_invalid_burner_booleans_are_rejected(tag):
    assert not parse_cook_session_status_payload(tlv(7, tlv(tag, b"\x02")), strict=True)[
        "control_evidence_valid"
    ]


def burner_spec(index=0, kind=10, stops=10):
    return tlv(17, tlv(1, bytes([index])) + tlv(2, bytes([kind])) + tlv(3, bytes([stops])))


@pytest.mark.parametrize(
    "payload",
    [
        b"",
        tlv(2, b"\x00"),
        tlv(2, b"\x01\x01") + burner_spec(),
        tlv(2, b"\x01") * 2 + burner_spec(),
        tlv(2, b"\x02") + burner_spec(),
        tlv(2, b"\x02") + burner_spec() * 2,
        tlv(2, b"\x01") + tlv(17, tlv(1, b"\x00") + tlv(2, b"\x0a")),
        tlv(2, b"\x01") + tlv(17, tlv(1, b"\x00") * 2 + tlv(2, b"\x0a") + tlv(3, b"\x0a")),
        tlv(2, b"\x01") + tlv(17, tlv(1, b"\x00") + tlv(2, b"\x0a\x0a") + tlv(3, b"\x0a")),
        tlv(2, b"\x01") + tlv(17, tlv(1, b"\x00") + tlv(2, b"\x0a") + b"\x03"),
    ],
)
def test_incomplete_burner_specs_never_grant_inventory(payload):
    assert not parse_reported_controls(payload, 11).burner_inventory


def test_a_burner_without_levels_stays_in_the_inventory():
    payload = tlv(2, b"\x02") + burner_spec(1, 12, stops=0) + burner_spec(0, 10)
    controls = parse_reported_controls(payload, 11)
    assert controls.burner_inventory == ((0, 10), (1, 12))
    assert controls.burners_without_levels == {1}
    assert not parse_reported_controls(payload, 10).burners_without_levels
    # An unclear list says nothing about any burner.
    assert not parse_reported_controls(payload + burner_spec(), 11).burners_without_levels


def test_inventory_is_versioned_and_sorted():
    payload = tlv(2, b"\x02") + burner_spec(1, 12) + burner_spec(0, 10)
    assert parse_reported_controls(payload, 11).burner_inventory == ((0, 10), (1, 12))
    assert not parse_reported_controls(payload, 10).burner_inventory
    assert parse_reported_controls(burner_spec(), 11).burner_inventory == ((0, 10),)


def test_ambiguous_status_keeps_readings():
    parsed = parse_cook_session_status_payload(tlv(3, b"\x01") + tlv(3, b"\x07"), strict=True)
    assert parsed["cook_mode"] == "manual"
    assert not parsed["control_evidence_valid"]
    assert parse_cook_session_status_payload(tlv(3, b"\x07"), strict=True)["control_evidence_valid"]


@pytest.mark.parametrize("tag", [4, 6, 7])
def test_duplicate_status_slots_are_ambiguous(tag):
    payload = tlv(tag, tlv(1, b"\x00")) * 2
    assert not parse_cook_session_status_payload(payload, strict=True)["control_evidence_valid"]
    assert not parse_cook_session_status_payload(tlv(tag, b""), strict=True)[
        "control_evidence_valid"
    ]


@pytest.mark.parametrize("tag", [2, 8, 11, 12, 13, 14, 15])
def test_a_field_no_command_uses_does_not_block_commands(tag):
    payload = tlv(3, b"\x01") + tlv(tag, b"\x01\x02\x03") * 2
    assert parse_cook_session_status_payload(payload, strict=True)["control_evidence_valid"]


def test_conflicting_and_torn_limits_remain_unusable():
    duplicate_field = tlv(13, tlv(1, b"\x64\x00") * 2 + tlv(2, b"\x84\x03"))
    assert parse_probe_limits(duplicate_field) == (TemperatureLimits(0, 0),)
    assert parse_probe_limits(b"\x0d") == (TemperatureLimits(0, 0),)
    with pytest.raises(ValueError):
        parse_capabilities(b"\x02")
    with pytest.raises(ValueError):
        parse_capabilities(tlv(2, b"\x01") * 2)
    with pytest.raises(ValueError):
        parse_capabilities(tlv(2, b"\x01\x02"))


def test_multiple_ranges_can_share_an_identifier():
    from tests_native.test_cook_commands import limit

    expected = (TemperatureLimits(100, 900, 0), TemperatureLimits(200, 800, 0))
    assert parse_probe_limits(limit(100, 900) + limit(200, 800)) == expected
    grill = limit(100, 900, tag=14) + limit(200, 800, tag=14)
    assert parse_reported_controls(grill, 11).grill_limits == expected
