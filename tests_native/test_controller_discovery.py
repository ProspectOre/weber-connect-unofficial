"""Controller discovery and qualification when advertisements lack a known model."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from homeassistant import config_entries
from homeassistant.components.bluetooth.match import ble_device_matches
from homeassistant.data_entry_flow import FlowResultType

from custom_components.weber_connect import bluetooth as transport
from custom_components.weber_connect.config_flow import WeberConnectConfigFlow
from custom_components.weber_connect.const import (
    CONF_TRANSPORT_FAMILY,
    CONF_VERIFY_GATT_FAMILY,
    DOMAIN,
)
from custom_components.weber_connect.models import CompanionIdentity, PairingResult
from custom_components.weber_connect.silabs_secure import SiLabsSigningKeys
from custom_components.weber_connect.transport_family import (
    JUNE_COMPANY_ID,
    SILABS_COMPANY_ID,
    SILABS_OTA_SERVICE_UUID,
    Qualification,
    TransportFamily,
    classify_advertisement,
    classify_discovery,
)
from custom_components.weber_connect.weber_cloud import CloudConfig

APPLIANCE_CHANNELS = {
    transport.COMMAND_UUID: {"write"},
    transport.RESPONSE_UUID: {"read", "notify"},
}


def advertisement(name: str) -> SimpleNamespace:
    return SimpleNamespace(
        address="AA:BB:CC:DD:EE:FF",
        name=name,
        source="",
        manufacturer_data={},
        service_uuids=[],
        service_data={},
        connectable=True,
    )


def gatt_connection(
    family: TransportFamily, *, wrong_service_session: bool = False
) -> SimpleNamespace:
    def service(uuid: str, characteristics: dict[str, set[str]]) -> SimpleNamespace:
        return SimpleNamespace(
            uuid=uuid,
            characteristics=[
                SimpleNamespace(uuid=key, properties=properties)
                for key, properties in characteristics.items()
            ],
        )

    channels = dict(APPLIANCE_CHANNELS)
    if family is TransportFamily.SABER:
        channels[transport.SESSION_UUID] = {"read", "write"}
        channels[transport.NOTIFICATION_UUID] = {"notify"}
    services = {1: service(transport.APPLIANCE_SERVICE_UUID, channels)}
    if family is TransportFamily.SILABS_APPLIANCE:
        services[2] = service(SILABS_OTA_SERVICE_UUID, {})
    if wrong_service_session:
        services[3] = service(
            "0000180a-0000-1000-8000-00805f9b34fb", {transport.SESSION_UUID: {"write"}}
        )

    def get_characteristic(uuid: str) -> SimpleNamespace | None:
        return next(
            (
                characteristic
                for service_info in services.values()
                for characteristic in service_info.characteristics
                if characteristic.uuid == uuid
            ),
            None,
        )

    return SimpleNamespace(
        is_connected=True,
        services=SimpleNamespace(services=services, get_characteristic=get_characteristic),
        start_notify=AsyncMock(),
        write_gatt_char=AsyncMock(),
        disconnect=AsyncMock(),
    )


@pytest.mark.parametrize(
    "name",
    [
        "SEARWOOD 600 1234",
        "Searwood 600",
        "searwood 600-1234",
        "Weber Connect Hub",
        "weber smart grill",
        "Connect Hub",
        "CONNECT HUB",
        "connect hub",
    ],
)
def test_hass_manifest_matches_the_name_only_candidates(name: str) -> None:
    path = Path(__file__).resolve().parents[1] / "custom_components/weber_connect/manifest.json"
    matchers = json.loads(path.read_text())["bluetooth"]
    info = advertisement(name)
    assert any(ble_device_matches(matcher, info) for matcher in matchers)
    info.connectable = False
    assert not any(ble_device_matches(matcher, info) for matcher in matchers)


@pytest.mark.parametrize("name", ["Searwoodland", "My Searwood 600", "Garage Speaker", "Grill"])
def test_unrecognized_names_do_not_trigger_automatic_pairing(name: str) -> None:
    assert classify_discovery(advertisement(name)) is None


def test_name_cannot_override_a_malformed_weber_advertisement() -> None:
    evidence = classify_discovery(
        SimpleNamespace(name="SEARWOOD 600", manufacturer_data={SILABS_COMPANY_ID: b""})
    )
    assert evidence.qualification is Qualification.INVALID_ADVERTISEMENT
    convincing_gatt = transport._gatt_shapes(gatt_connection(TransportFamily.SILABS_APPLIANCE))
    assert transport.classify_service_shapes(evidence, convincing_gatt) is evidence


@pytest.mark.parametrize(
    ("family", "markers"),
    [
        (TransportFamily.SABER, ("appliance_channels", "saber_session", "saber_notifications")),
        (TransportFamily.SILABS_APPLIANCE, ("appliance_channels", "silabs_ota")),
        (TransportFamily.UNKNOWN, ("appliance_channels",)),
    ],
)
@pytest.mark.parametrize("automatic", [False, True])
@pytest.mark.parametrize("name", ["SEARWOOD 600 1234", "SmokeFire 0638", "Weber Connect Hub"])
async def test_name_only_candidates_check_gatt_before_cloud_or_pairing(
    hass: object, automatic: bool, family: TransportFamily, markers: tuple[str, ...], name: str
) -> None:
    info = advertisement(name)
    flow = WeberConnectConfigFlow()
    flow.hass = hass  # type: ignore[assignment]
    flow.context = {}
    flow.async_set_unique_id = AsyncMock()  # type: ignore[method-assign]
    flow._abort_if_unique_id_configured = Mock()  # type: ignore[method-assign]
    client = gatt_connection(family, wrong_service_session=family is TransportFamily.UNKNOWN)
    with (
        patch(
            "custom_components.weber_connect.config_flow.bluetooth.async_discovered_service_info",
            return_value=[info],
        ),
        patch.object(transport, "_connect", new=AsyncMock(return_value=client)),
        patch.object(
            flow, "async_step_preparing", new=AsyncMock(return_value={"step_id": "preparing"})
        ) as prepare,
    ):
        if automatic:
            selected = await flow.async_step_bluetooth(info)
        else:
            assert (await flow.async_step_user())["step_id"] == "user"
            selected = await flow.async_step_user({"address": info.address})
        assert selected["step_id"] == "confirm"
        assert flow._transport_evidence.qualification is Qualification.NEEDS_GATT
        result = await flow.async_step_confirm({})
    assert flow._transport_evidence.family is family
    assert flow._transport_evidence.gatt_markers == markers
    client.start_notify.assert_not_awaited()
    client.write_gatt_char.assert_not_awaited()
    client.disconnect.assert_awaited_once()
    if family is TransportFamily.UNKNOWN:
        assert result["step_id"] == "protocol_qualification"
        prepare.assert_not_awaited()
        assert flow._support_snapshot["protocol"]["gatt_markers"] == list(markers)
    else:
        assert result["step_id"] == "preparing"
        prepare.assert_awaited_once()
        keys = SiLabsSigningKeys.generate()
        flow._identity = CompanionIdentity(bytes(16).hex(), keys.public_key.hex())
        flow._silabs_signing_keys = keys
        flow._cloud_config = CloudConfig("id", "example-password")
        pairing_method = "async_pair" if family is TransportFamily.SABER else "async_pair_silabs"
        with patch(
            f"custom_components.weber_connect.config_flow.{pairing_method}", new_callable=AsyncMock
        ) as pairing:
            flow._start_pairing()
            await flow._pairing_task
        assert pairing.await_args.kwargs["verify_gatt_family"] is True


@pytest.mark.parametrize("family", [TransportFamily.SABER, TransportFamily.SILABS_APPLIANCE])
async def test_pairing_stops_if_new_gatt_connection_has_no_expected_marker(
    family: TransportFamily,
) -> None:
    # After disconnect/reconnect, the actual path must independently show the
    # same protocol. Shared channels alone still cannot authorize commands.
    client = gatt_connection(TransportFamily.UNKNOWN)
    keys = SiLabsSigningKeys.generate()
    identity = CompanionIdentity(bytes(16).hex(), keys.public_key.hex())
    with (
        patch.object(transport, "_connect", new=AsyncMock(return_value=client)),
        pytest.raises(transport.WeberBluetoothError, match="protocol could not be verified"),
    ):
        if family is TransportFamily.SABER:
            await transport.async_pair(object(), "address", identity, verify_gatt_family=True)
        else:
            await transport.async_pair_silabs(
                object(), "address", identity, keys, verify_gatt_family=True
            )
    client.start_notify.assert_not_awaited()
    client.write_gatt_char.assert_not_awaited()
    client.disconnect.assert_awaited_once()


@pytest.mark.parametrize("family", [TransportFamily.SABER, TransportFamily.SILABS_APPLIANCE])
def test_pairing_connection_with_same_marker_passes_the_check(family: TransportFamily) -> None:
    transport._verify_gatt_family(gatt_connection(family), family)


def test_portable_service_conflicts_with_name_only_appliance() -> None:
    client = gatt_connection(TransportFamily.SABER)
    client.services.services[2] = SimpleNamespace(
        uuid=transport.PORTABLE_SERVICE_UUID, characteristics=[]
    )
    evidence = classify_discovery(advertisement("SEARWOOD 600"))
    qualified = transport.classify_service_shapes(evidence, transport._gatt_shapes(client))
    assert qualified.qualification is Qualification.UNKNOWN_CONTROLLER
    assert "portable_service" in qualified.gatt_markers


def test_conflicting_saber_and_silabs_markers_do_not_select_a_family() -> None:
    client = gatt_connection(TransportFamily.SABER)
    client.services.services[2] = SimpleNamespace(uuid=SILABS_OTA_SERVICE_UUID, characteristics=[])
    evidence = classify_discovery(advertisement("SEARWOOD 600"))
    qualified = transport.classify_service_shapes(evidence, transport._gatt_shapes(client))
    assert qualified.qualification is Qualification.UNKNOWN_CONTROLLER
    assert qualified.gatt_markers == (
        "appliance_channels",
        "saber_session",
        "saber_notifications",
        "silabs_ota",
    )


@pytest.mark.parametrize("missing", [transport.SESSION_UUID, transport.NOTIFICATION_UUID])
def test_a_single_saber_characteristic_is_insufficient(missing: str) -> None:
    client = gatt_connection(TransportFamily.SABER)
    service = client.services.services[1]
    service.characteristics = [item for item in service.characteristics if item.uuid != missing]
    evidence = classify_discovery(advertisement("SEARWOOD 600"))
    qualified = transport.classify_service_shapes(evidence, transport._gatt_shapes(client))
    assert qualified.qualification is Qualification.UNKNOWN_CONTROLLER


@pytest.mark.parametrize(
    "service_uuid", [transport.APPLIANCE_SERVICE_UUID, transport.PORTABLE_SERVICE_UUID]
)
def test_proprietary_service_is_discoverable_without_a_recognized_name(service_uuid: str) -> None:
    info = advertisement("Controller ABCD")
    info.service_uuids = [service_uuid]
    matchers = json.loads(
        (
            Path(__file__).resolve().parents[1] / "custom_components/weber_connect/manifest.json"
        ).read_text()
    )["bluetooth"]
    assert any(ble_device_matches(matcher, info) for matcher in matchers)
    evidence = classify_discovery(info)
    assert evidence.qualification is Qualification.NEEDS_GATT
    assert evidence.verify_gatt_family

    info.service_uuids = [SILABS_OTA_SERVICE_UUID]
    assert classify_discovery(info) is None
    assert not any(ble_device_matches(matcher, info) for matcher in matchers)


def test_unknown_legacy_model_can_qualify_on_legacy_protocol_evidence() -> None:
    evidence = classify_advertisement({JUNE_COMPANY_ID: b"\xff"})
    assert evidence.qualification is Qualification.NEEDS_GATT
    saber_gatt = transport._gatt_shapes(gatt_connection(TransportFamily.SABER))
    silabs_gatt = transport._gatt_shapes(gatt_connection(TransportFamily.SILABS_APPLIANCE))
    qualified = transport.classify_service_shapes(evidence, saber_gatt)
    assert qualified.family is TransportFamily.SABER
    assert qualified.model_id == 255
    assert (
        transport.classify_service_shapes(evidence, silabs_gatt).family is TransportFamily.UNKNOWN
    )


def test_unidentified_portable_is_recognized_but_blocked() -> None:
    evidence = classify_discovery(advertisement("Probe Z"), selected_by_user=True)
    qualified = transport.classify_service_shapes(
        evidence,
        {transport.PORTABLE_SERVICE_UUID: set(), transport.PORTABLE_TEMPERATURE_UUID: {"read"}},
    )
    assert qualified.family is TransportFamily.PORTABLE
    assert qualified.qualification is Qualification.NEEDS_AUTHENTICATION


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("with_recognized_candidate", [False, True])
@pytest.mark.parametrize("family", [TransportFamily.SABER, TransportFamily.UNKNOWN])
async def test_home_assistant_checks_unlisted_controllers_only_on_request(
    hass, with_recognized_candidate: bool, family: TransportFamily
) -> None:
    info = advertisement("Other grill name")
    speaker = advertisement("Another device")
    speaker.address = "11:22:33:44:55:66"
    speaker.connectable = False
    discoveries = [info, speaker]
    if with_recognized_candidate:
        other_hub = advertisement("Weber Connect Hub")
        other_hub.address = "CC:BB:AA:DD:DD:DD"
        discoveries.append(other_hub)
    client = gatt_connection(family)
    with (
        patch("homeassistant.setup._async_process_dependencies", new=AsyncMock(return_value=[])),
        patch(
            "custom_components.weber_connect.config_flow.bluetooth.async_discovered_service_info",
            return_value=discoveries,
        ),
        patch.object(transport, "_connect", new=AsyncMock(return_value=client)) as connect,
        patch.object(
            WeberConnectConfigFlow,
            "async_step_preparing",
            new=AsyncMock(return_value={"type": FlowResultType.FORM, "step_id": "preparing"}),
        ) as prepare,
    ):
        start = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
        flow_id = start["flow_id"]
        if with_recognized_candidate:
            assert start["step_id"] == "user"
            nearby_action = {"address": "check_nearby"}
        else:
            assert start["step_id"] == "no_devices"
            nearby_action = {"next_step_id": "nearby_device"}
        picked = await hass.config_entries.flow.async_configure(flow_id, nearby_action)
        assert picked["step_id"] == "nearby_device"
        addresses = next(iter(picked["data_schema"].schema.values())).container
        assert info.address in addresses
        assert speaker.address not in addresses
        selected = await hass.config_entries.flow.async_configure(
            flow_id, {"address": info.address}
        )
        assert selected["step_id"] == "confirm"
        connect.assert_not_awaited()
        checked = await hass.config_entries.flow.async_configure(flow_id, {})
        assert checked["step_id"] == (
            "preparing" if family is TransportFamily.SABER else "protocol_qualification"
        )
        prepare_calls = 1 if family is TransportFamily.SABER else 0
        assert prepare.await_count == prepare_calls
        connect.assert_awaited_once_with(hass, info.address, use_services_cache=False)
        client.write_gatt_char.assert_not_awaited()
        client.start_notify.assert_not_awaited()
        client.disconnect.assert_awaited_once()
        hass.config_entries.flow.async_abort(flow_id)


@pytest.mark.parametrize(
    "source", [config_entries.SOURCE_REAUTH, config_entries.SOURCE_RECONFIGURE]
)
@pytest.mark.parametrize(
    "available_family", [TransportFamily.SABER, TransportFamily.SILABS_APPLIANCE]
)
async def test_repair_preserves_required_protocol_when_advertisement_has_expired(
    hass: object, source: str, available_family: TransportFamily
) -> None:
    info = advertisement("Name may change")
    flow = WeberConnectConfigFlow()
    flow.hass = hass
    flow.context = {"source": source}
    flow._async_in_progress = Mock(return_value=False)
    flow._get_repair_entry = Mock(
        return_value=SimpleNamespace(
            entry_id="saved",
            unique_id=info.address,
            title="Saved controller",
            data={
                "address": info.address,
                "transport_family": "saber",
                CONF_VERIFY_GATT_FAMILY: True,
            },
        )
    )
    flow.async_set_unique_id = AsyncMock()
    client = gatt_connection(available_family)
    with (
        patch(
            "custom_components.weber_connect.config_flow.bluetooth.async_discovered_service_info",
            return_value=[],
        ),
        patch.object(transport, "_connect", new=AsyncMock(return_value=client)),
        patch.object(
            flow, "async_step_preparing", new=AsyncMock(return_value={"step_id": "preparing"})
        ) as prepare,
    ):
        # The repair stays locked to the entry even if someone reaches the
        # unlisted-device step.
        assert (await flow.async_step_nearby_device())["step_id"] == "reauth_confirm"
        assert flow._transport_evidence.qualification is Qualification.NEEDS_GATT
        assert (await flow.async_step_reauth_confirm({}))["step_id"] == "confirm"
        selected = await flow.async_step_confirm({})
        assert flow._address == info.address
        assert flow._transport_evidence.verify_gatt_family
        if available_family is TransportFamily.SABER:
            assert selected["step_id"] == "preparing"
            prepare.assert_awaited_once()
        else:
            assert selected["step_id"] == "protocol_qualification"
            prepare.assert_not_awaited()
        client.write_gatt_char.assert_not_awaited()
        client.disconnect.assert_awaited_once()


@pytest.mark.parametrize(
    "source", [config_entries.SOURCE_REAUTH, config_entries.SOURCE_RECONFIGURE]
)
@pytest.mark.parametrize(
    "persisted_family", [TransportFamily.SABER, TransportFamily.SILABS_APPLIANCE]
)
@pytest.mark.parametrize("same_family", [True, False])
async def test_strict_repair_qualifies_saved_family_before_dispatching_pairing(
    hass: object,
    source: str,
    persisted_family: TransportFamily,
    same_family: bool,
) -> None:
    """Repairs pair only after current GATT confirms the saved protocol family."""

    available_family = (
        persisted_family
        if same_family
        else (
            TransportFamily.SILABS_APPLIANCE
            if persisted_family is TransportFamily.SABER
            else TransportFamily.SABER
        )
    )
    address = "AA:BB:CC:DD:EE:FF"
    company_id = JUNE_COMPANY_ID if persisted_family is TransportFamily.SABER else SILABS_COMPANY_ID
    entry = SimpleNamespace(
        entry_id="saved",
        unique_id=address,
        title="Saved controller",
        data={
            "address": address,
            CONF_TRANSPORT_FAMILY: persisted_family.value,
            CONF_VERIFY_GATT_FAMILY: True,
            "manufacturer_id": company_id,
        },
    )
    flow = WeberConnectConfigFlow()
    flow.hass = hass
    flow.context = {"source": source}
    flow._async_in_progress = Mock(return_value=False)
    flow._get_repair_entry = Mock(return_value=entry)
    flow.async_set_unique_id = AsyncMock()
    flow._async_prepare_cloud_companion = AsyncMock()
    client = gatt_connection(available_family)

    with (
        patch.object(transport, "_connect", new=AsyncMock(return_value=client)),
        patch(
            "custom_components.weber_connect.config_flow.async_pair", new_callable=AsyncMock
        ) as saber_pair,
        patch(
            "custom_components.weber_connect.config_flow.async_pair_silabs",
            new_callable=AsyncMock,
        ) as silabs_pair,
    ):
        if source == config_entries.SOURCE_REAUTH:
            result = await flow.async_step_reauth(entry.data)
        else:
            result = await flow.async_step_reconfigure()
        assert result["step_id"] == "reauth_confirm"
        result = await flow.async_step_reauth_confirm({})
        assert result["step_id"] == "confirm"
        result = await flow.async_step_confirm({})

        if not same_family:
            assert result["step_id"] == "protocol_qualification"
            saber_pair.assert_not_awaited()
            silabs_pair.assert_not_awaited()
        else:
            assert result["step_id"] == "pairing"
            result = await flow.async_step_pairing()
            assert result["step_id"] == "cloud"
            await hass.async_block_till_done()
            if persisted_family is TransportFamily.SABER:
                saber_pair.assert_awaited_once()
                silabs_pair.assert_not_awaited()
                assert saber_pair.await_args.kwargs["verify_gatt_family"] is True
            else:
                silabs_pair.assert_awaited_once()
                saber_pair.assert_not_awaited()
                assert silabs_pair.await_args.kwargs["verify_gatt_family"] is True

    client.write_gatt_char.assert_not_awaited()
    client.disconnect.assert_awaited_once()


@pytest.mark.parametrize(
    ("family", "qualification"),
    [
        (TransportFamily.SABER, Qualification.PAIRING_READY),
        (TransportFamily.SILABS_APPLIANCE, Qualification.NEEDS_GATT),
    ],
)
async def test_name_only_advertisement_does_not_override_existing_pairing(
    hass: object, family: TransportFamily, qualification: Qualification
) -> None:
    info = advertisement("Weber Connect controller")
    flow = WeberConnectConfigFlow()
    flow.hass = hass
    flow.context = {"source": "reauth"}
    flow._async_in_progress = Mock(return_value=False)
    flow._get_repair_entry = Mock(
        return_value=SimpleNamespace(
            entry_id="saved",
            unique_id=info.address,
            title="Saved controller",
            data={"address": info.address, "transport_family": family.value},
        )
    )
    flow.async_set_unique_id = AsyncMock()
    with patch(
        "custom_components.weber_connect.config_flow.bluetooth.async_discovered_service_info",
        return_value=[info],
    ):
        assert (await flow.async_step_reauth({}))["step_id"] == "reauth_confirm"
    assert flow._transport_evidence.family is family
    assert flow._transport_evidence.qualification is qualification


async def test_verified_gatt_requirement_is_stored_with_new_entry(hass: object) -> None:
    address = advertisement("SEARWOOD 600").address
    flow = WeberConnectConfigFlow()
    flow.hass = hass
    flow._address = address
    flow._identity = CompanionIdentity("11" * 16, "22" * 64)
    flow._cloud_config = CloudConfig("id", "example-password")
    flow._pairing_result = PairingResult(11, "ab" * 16)
    flow._transport_evidence = transport.classify_service_shapes(
        classify_discovery(advertisement("SEARWOOD 600")),
        transport._gatt_shapes(gatt_connection(TransportFamily.SABER)),
    )
    with patch("custom_components.weber_connect.config_flow.WeberCloudClient") as cloud:
        cloud.return_value.associated_appliances.return_value = [{"appliance_id": "ab" * 16}]
        data = await flow._async_cloud_setup()
    assert data[CONF_VERIFY_GATT_FAMILY] is True
    assert data["transport_family"] == "saber"
