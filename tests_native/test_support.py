"""Support reports must work before setup and must never export raw secrets."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pytest
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.weber_connect import bluetooth as transport
from custom_components.weber_connect.config_flow import WeberConnectConfigFlow
from custom_components.weber_connect.const import CONF_MESSAGE_VERSION, DOMAIN
from custom_components.weber_connect.diagnostics import async_get_config_entry_diagnostics
from custom_components.weber_connect.models import ServiceListSummary
from custom_components.weber_connect.saber_frames import build_command_frame
from custom_components.weber_connect.support import (
    SupportEvent,
    SupportJournal,
    bluetooth_summary,
    cloud_telemetry_metrics,
    error_category,
    pairing_service_lists,
    remember_pairing_service_list,
    report_placeholders,
    start_pairing_service_lists,
    support_report,
)

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")
SECRET = "secret-token-with-private-address@example.com"


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (None, "none"),
        (TimeoutError(), "timeout"),
        (RuntimeError(SECRET), "unclassified_error"),
        ("The hub is not reachable from an active adapter", "no_connectable_adapter"),
        ("Every connection slot is busy", "bluetooth_slots_busy"),
        ("Bluetooth connection could not be established", "bluetooth_connection_failed"),
        ("Bluetooth services changed", "bluetooth_services_unavailable"),
        ("The appliance closed the Bluetooth connection", "appliance_disconnected"),
        ("unsupported encrypted response", "unsupported_encrypted_response"),
        ("invalid transport frame", "invalid_transport_frame"),
        ("corrupted protocol envelope", "invalid_protocol_envelope"),
        ("The hub did not confirm pairing", "pairing_confirmation_timeout"),
        ("The hub returned DENIED for pairing", "pairing_rejected"),
        ("The controller no longer recognizes this pairing. Pair it again.", "pairing_forgotten"),
        ("invalid credentials", "credentials_rejected"),
        ("HTTP 401", "cloud_unauthorized"),
        ("HTTP 403", "cloud_forbidden"),
        ("TimeoutError: " + SECRET, "timeout"),
        ("request timed out", "timeout"),
        ("Could not reach Weber cloud: " + SECRET, "cloud_unreachable"),
    ],
)
def test_error_categories_do_not_echo_source_text(
    error: Exception | str | None, expected: str
) -> None:
    assert error_category(error) == expected


def test_report_is_bounded_copyable_and_excludes_exception_text() -> None:
    journal = SupportJournal()
    for _ in range(30):
        journal.record(SupportEvent.HANDSHAKE)
    try:
        raise RuntimeError(SECRET)
    except RuntimeError as error:
        journal.record(SupportEvent.FAILED, error)
    report = support_report(stage="pairing_failed", journal=journal)
    assert len(report["events"]) == 16
    placeholders = report_placeholders(report)
    assert SECRET not in str(placeholders)
    assert __file__ not in str(placeholders)
    assert report["events"][-1]["locations"] == []
    assert json.loads(placeholders["report"]) == report
    body = parse_qs(urlsplit(placeholders["report_url"]).query)["body"][0]
    assert json.loads(body.split("```json\n")[1].split("\n```")[0]) == report
    assert len(placeholders["report_url"]) < 8000
    assert report["integration_version"] and report["home_assistant_version"]


@pytest.mark.parametrize(
    "shape", ["envelope_only", "extra", "truncated", "bad_crc", "opaque", "raw"]
)
def test_rejected_pairing_frames_export_structure_without_packet_contents(shape: str) -> None:
    frame = build_command_frame(1, 11, 0x85, SECRET.encode())
    if shape == "envelope_only":
        frame = frame[6:]
    elif shape == "extra":
        frame += SECRET.encode()
    elif shape == "truncated":
        frame = frame[:-1]
    elif shape == "bad_crc":
        damaged = bytearray(frame)
        damaged[-2] ^= 0xFF
        frame = bytes(damaged)
    elif shape == "opaque":
        opaque = bytearray(frame)
        opaque[7] = 1
        opaque[-2] = transport.crc8(bytes(opaque[7:-2]))
        frame = bytes(opaque)
    else:
        frame = SECRET.encode()
    journal = SupportJournal()
    with pytest.raises(transport.WeberBluetoothFrameError) as caught:
        transport._pairing_payload(frame)
    journal.record(SupportEvent.FAILED, caught.value)
    report = support_report(stage="pairing_failed", journal=journal)
    summary = report["events"][-1]["bluetooth_frame"]
    assert summary["received_bytes"] == len(frame)
    assert set(summary) == {
        "received_bytes",
        "transport_present",
        "transport_length_ok",
        "transport_has_extra",
        "envelope_present",
        "envelope_crc_ok",
        "envelope_tail_ok",
        "envelope_body_length",
        "envelope_has_nonzero_count",
        "envelope_has_nonzero_check_byte",
    }
    if shape == "envelope_only":
        assert summary["transport_present"] is False
        assert summary["envelope_present"] is True
        assert summary["envelope_crc_ok"] is True
    if shape == "opaque":
        assert summary["envelope_body_length"] == len(SECRET.encode()) + 2
        assert summary["envelope_has_nonzero_count"] is True
        assert summary["envelope_has_nonzero_check_byte"] is False
    assert SECRET not in str(report_placeholders(report))
    assert SECRET.encode().hex(":") not in str(report)


def test_report_ignores_arbitrary_protocol_metadata() -> None:
    journal = SupportJournal()
    error = RuntimeError(SECRET)
    error.frame_summary = {"raw": SECRET}
    journal.record(SupportEvent.FAILED, error)
    assert "bluetooth_frame" not in journal.snapshot()[-1]
    assert SECRET not in str(journal.snapshot())


@pytest.mark.parametrize("path", ["local", "remote", "unknown"])
def test_bluetooth_summary_excludes_names_addresses_and_payloads(hass: object, path: str) -> None:
    source = None if path == "unknown" else SECRET
    info = SimpleNamespace(address=SECRET, source=SECRET, name=SECRET, rssi=-62)
    device = SimpleNamespace(
        scanner=SimpleNamespace(source=SECRET, connector=path == "remote"),
        advertisement=SimpleNamespace(rssi=-62),
    )
    with (
        patch(
            "custom_components.weber_connect.support.bluetooth.async_discovered_service_info",
            return_value=[info],
        ),
        patch(
            "custom_components.weber_connect.support.bluetooth.async_scanner_devices_by_address",
            return_value=[device],
        ),
    ):
        summary = bluetooth_summary(hass, SECRET, source)
    assert summary["selected_connectable"] is True
    assert summary["path_kind"] == path
    assert summary["selected_rssi"] == (-62 if path != "unknown" else None)
    assert SECRET not in str(summary)


def test_bluetooth_advertisement_only_and_unavailable(hass: object) -> None:
    with (
        patch(
            "custom_components.weber_connect.support.bluetooth.async_discovered_service_info",
            side_effect=[[SimpleNamespace(address=SECRET)], []],
        ),
        patch(
            "custom_components.weber_connect.support.bluetooth.async_scanner_devices_by_address",
            return_value=[],
        ),
    ):
        summary = bluetooth_summary(hass, SECRET)
    assert summary["selected_advertisement_visible"] is True
    assert summary["selected_connectable"] is False
    assert summary["selected_rssi"] is None
    with patch(
        "custom_components.weber_connect.support.bluetooth.async_discovered_service_info",
        side_effect=KeyError,
    ):
        assert bluetooth_summary(hass, None) == {"available": False}


def test_bluetooth_summary_matches_actual_connected_source(hass: object) -> None:
    local = SimpleNamespace(address=SECRET, source="local", rssi=-88)
    proxy = SimpleNamespace(address=SECRET, source="proxy", rssi=-46)
    with (
        patch(
            "custom_components.weber_connect.support.bluetooth.async_discovered_service_info",
            return_value=[local, proxy],
        ),
        patch(
            "custom_components.weber_connect.support.bluetooth.async_scanner_devices_by_address",
            return_value=[
                SimpleNamespace(
                    scanner=SimpleNamespace(source="local", connector=False),
                    advertisement=SimpleNamespace(rssi=-88),
                ),
                SimpleNamespace(
                    scanner=SimpleNamespace(source="proxy", connector=True),
                    advertisement=SimpleNamespace(rssi=-46),
                ),
            ],
        ),
    ):
        summary = bluetooth_summary(hass, SECRET, "local")
    assert summary["selected_rssi"] == -88
    assert summary["path_kind"] == "local"


def test_bluetooth_summary_marks_missing_actual_source_unknown(hass: object) -> None:
    local = SimpleNamespace(address=SECRET, source="local", rssi=-88)
    proxy = SimpleNamespace(address=SECRET, source="proxy", rssi=-46)
    with (
        patch(
            "custom_components.weber_connect.support.bluetooth.async_discovered_service_info",
            return_value=[local, proxy],
        ),
        patch(
            "custom_components.weber_connect.support.bluetooth.async_scanner_devices_by_address",
            return_value=[
                SimpleNamespace(
                    scanner=SimpleNamespace(source="local", connector=False),
                    advertisement=SimpleNamespace(rssi=-88),
                ),
                SimpleNamespace(
                    scanner=SimpleNamespace(source="proxy", connector=True),
                    advertisement=SimpleNamespace(rssi=-46),
                ),
            ],
        ),
    ):
        summary = bluetooth_summary(hass, SECRET, "retired-source")
    assert summary["selected_rssi"] is None
    assert summary["path_kind"] == "unknown"


@pytest.mark.parametrize("error", [KeyError, RuntimeError])
def test_bluetooth_summary_handles_scanner_disappearing(
    hass: object, error: type[Exception]
) -> None:
    """A vanished scanner keeps diagnostics available with an unknown path."""
    with (
        patch(
            "custom_components.weber_connect.support.bluetooth.async_discovered_service_info",
            return_value=[],
        ),
        patch(
            "custom_components.weber_connect.support.bluetooth.async_scanner_devices_by_address",
            return_value=[],
        ),
        patch(
            "custom_components.weber_connect.support.bluetooth.async_scanner_by_source",
            side_effect=error("scanner unavailable"),
        ),
    ):
        summary = bluetooth_summary(hass, SECRET, "proxy-source")

    assert summary["available"] is True
    assert summary["selected_connectable"] is False
    assert summary["path_kind"] == "unknown"
    assert SECRET not in str(summary)


@pytest.mark.parametrize(
    "stage",
    [
        "no_devices",
        "pairing_failed",
        "cloud_preparation_failed",
        "cloud_not_linked",
        "cloud_unavailable",
        "setup_failed",
    ],
)
async def test_every_failure_offers_report_and_return_preserves_attempt(
    hass: object, stage: str
) -> None:
    flow = WeberConnectConfigFlow()
    flow.hass = hass
    flow.context = {}
    identity = flow._identity = SimpleNamespace(companion_id=SECRET, public_key=SECRET)
    flow._address = SECRET
    flow._pairing_failure_reason = SECRET
    flow._support_journal.record(SupportEvent.REQUESTED)
    flow._support_journal.record(SupportEvent.FAILED, RuntimeError(SECRET))
    menu = await getattr(flow, f"async_step_{stage}")()
    assert "support" in menu["menu_options"]
    result = await flow.async_step_support()
    assert result["type"] is FlowResultType.MENU
    assert SECRET not in str(result["description_placeholders"])
    report = json.loads(result["description_placeholders"]["report"])
    assert report["stage"] == stage
    assert report["events"][-2]["event"] == "pairing_request_sent"
    assert report["pairing_complete"] is False
    with patch(
        "custom_components.weber_connect.config_flow.bluetooth_summary",
        side_effect=AssertionError("Returning must not sample changed Bluetooth state"),
    ):
        returned = await flow.async_step_return_to_error()
        reopened = await flow.async_step_support()
    assert reopened["description_placeholders"] == result["description_placeholders"]
    assert returned["menu_options"] == menu["menu_options"]
    assert returned.get("description_placeholders") == menu.get("description_placeholders")
    assert returned["step_id"] == stage
    assert flow._identity is identity
    assert flow._pairing_task is None


async def test_unloaded_entry_can_download_report_without_credentials(hass: object) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN, data={"cloud_password": SECRET, CONF_MESSAGE_VERSION: SECRET}
    )
    entry.add_to_hass(hass)
    result = await async_get_config_entry_diagnostics(hass, entry)
    assert result["support_report"]["runtime_loaded"] is False
    assert result["support_report"]["message_version"] is None
    assert SECRET not in str(result)


def test_runtime_report_excludes_names_and_unsafe_metadata() -> None:
    journal = SupportJournal()
    journal.record(SupportEvent.DISCONNECTED, "timeout " + SECRET)
    coordinator = SimpleNamespace(
        data={"software_version": "2.0.3_7398", "hardware_version": SECRET},
        successful_updates=3,
        failed_updates=2,
        consecutive_failures=2,
        last_error=SECRET,
        support_journal=journal,
    )
    entry = SimpleNamespace(
        data={CONF_MESSAGE_VERSION: 11}, runtime_data=SimpleNamespace(coordinator=coordinator)
    )
    report = support_report(stage="settings", entry=entry)
    assert report["software_version"] == "2.0.3_7398"
    assert report["hardware_version"] is None
    assert report["message_version"] == 11
    assert report["last_error"] == "unclassified_error"
    assert report["events"][-1]["error"] == "timeout"
    assert SECRET not in str(report)


async def test_support_navigation_through_home_assistant_flow_manager(hass: object) -> None:
    from unittest.mock import AsyncMock

    with (
        patch("homeassistant.setup._async_process_dependencies", new=AsyncMock(return_value=[])),
        patch(
            "custom_components.weber_connect.config_flow.bluetooth.async_discovered_service_info",
            return_value=[],
        ),
    ):
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
        assert result["step_id"] == "no_devices"
        flow_id = result["flow_id"]
        result = await hass.config_entries.flow.async_configure(
            flow_id, {"next_step_id": "support"}
        )
        assert result["step_id"] == "support"
        assert "report_url" in result["description_placeholders"]
        result = await hass.config_entries.flow.async_configure(
            flow_id, {"next_step_id": "return_to_error"}
        )
        assert result["step_id"] == "no_devices"
        assert result["flow_id"] == flow_id
        assert not hass.config_entries.async_entries(DOMAIN)
        hass.config_entries.flow.async_abort(flow_id)


async def test_pairing_report_keeps_visibility_before_cleanup(hass: object) -> None:
    from unittest.mock import AsyncMock

    from custom_components.weber_connect.bluetooth import WeberBluetoothError
    from custom_components.weber_connect.transport_family import (
        Qualification,
        TransportEvidence,
        TransportFamily,
    )

    flow = WeberConnectConfigFlow()
    flow.hass = hass
    flow.context = {}
    flow._address = SECRET
    flow._identity = SimpleNamespace()
    flow._cloud_config = SimpleNamespace()
    flow._transport_evidence = TransportEvidence(
        TransportFamily.SABER, Qualification.PAIRING_READY, company_id=0x07C5, model_id=1
    )

    def bluetooth_summary_for_source(
        _hass: object, _address: str | None, source: str | None = None
    ) -> dict[str, object]:
        if source == "proxy-source":
            return {
                "available": True,
                "device_selected": True,
                "selected_advertisement_visible": True,
                "selected_connectable": True,
                "selected_rssi": -46,
                "path_kind": "remote",
            }
        return {
            "available": True,
            "device_selected": True,
            "selected_advertisement_visible": True,
            "selected_connectable": True,
            "selected_rssi": None,
            "path_kind": "unknown",
        }

    async def fail_after_connection(*args: object, **kwargs: object) -> None:
        callback = kwargs["connection_callback"]
        callback("proxy-source")  # type: ignore[operator]
        raise WeberBluetoothError("The hub did not confirm pairing")

    with (
        patch(
            "custom_components.weber_connect.config_flow.bluetooth_summary",
            side_effect=bluetooth_summary_for_source,
        ),
        patch(
            "custom_components.weber_connect.config_flow.async_pair",
            new=AsyncMock(side_effect=fail_after_connection),
        ),
    ):
        await flow.async_step_pairing()
        await hass.async_block_till_done()
        await flow.async_step_pairing()
    with patch("custom_components.weber_connect.config_flow.bluetooth_summary", return_value={}):
        await flow.async_step_pairing_failed()
    report = json.loads((await flow.async_step_support())["description_placeholders"]["report"])
    assert report["bluetooth"] == {
        "available": True,
        "device_selected": True,
        "selected_advertisement_visible": True,
        "selected_connectable": True,
        "selected_rssi": -46,
        "path_kind": "remote",
        "captured_at": "pairing_attempt_connected",
    }
    flow._reset_setup()
    assert flow._pairing_bluetooth is None


def test_cloud_fuel_metrics_export_fixed_code_buckets_only() -> None:
    session = SimpleNamespace(
        fuel_level_code_counts={"0": 3, "5": 2, "reserved": 1, SECRET: 9},
        fuel_level_invalid_field_count=4,
    )
    metrics = cloud_telemetry_metrics(session)
    assert metrics["fuel_level_code_counts"] == {
        "0": 3,
        "1": 0,
        "2": 0,
        "3": 0,
        "4": 0,
        "5": 2,
        "reserved": 1,
    }
    assert metrics["fuel_level_invalid_field_count"] == 4
    assert SECRET not in str(metrics)
    assert cloud_telemetry_metrics(None)["fuel_level_code_counts"]["0"] == 0


def test_report_link_stays_short_with_the_most_service_lists() -> None:
    """Three connections of three tries each, all empty, must still fit a link."""
    worst = ServiceListSummary(
        local_adapter=False,
        first_services=10,
        first_complete=False,
        services=10,
        complete=False,
        settled=False,
        link_lost=False,
        seconds=3.25,
        missing=("service", "command", "response"),
    )
    journal = SupportJournal()
    for event in (SupportEvent.DISCOVERY, SupportEvent.PREPARING, SupportEvent.CONNECTING):
        journal.record(event)
    hass = SimpleNamespace(data={})
    for _ in range(12):
        remember_pairing_service_list(hass, "one", worst)
    for _ in range(9):
        journal.record_service_list(worst)
    for _ in range(4):
        journal.record(SupportEvent.FAILED, RuntimeError(SECRET))
    report = support_report(stage="pairing_failed", journal=journal)
    assert report["events"][3]["service_list"] == pairing_service_lists(hass, "one")[0]
    assert len(report_placeholders(report)["report_url"]) < 8000
    assert len(pairing_service_lists(hass, "one")) == 9
    assert pairing_service_lists(hass, "other") == []
    start_pairing_service_lists(hass, "one")
    assert pairing_service_lists(hass, "one") == []
