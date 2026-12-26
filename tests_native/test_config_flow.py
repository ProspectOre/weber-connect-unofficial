"""End-to-end native config-flow tests against Home Assistant."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Generator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar
from unittest.mock import AsyncMock, Mock, patch

import pytest
from homeassistant import config_entries
from homeassistant.const import CONF_ADDRESS
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.weber_connect import async_setup_entry
from custom_components.weber_connect import bluetooth as transport
from custom_components.weber_connect.bluetooth import WeberBluetoothError
from custom_components.weber_connect.config_flow import WeberConnectConfigFlow
from custom_components.weber_connect.const import (
    CONF_APPLIANCE_ID,
    CONF_CLOUD_PASSWORD,
    CONF_COMPANION_ID,
    CONF_PROBES,
    DOMAIN,
)
from custom_components.weber_connect.models import CompanionIdentity, PairingResult
from custom_components.weber_connect.options import ConnectionMode, ControlAccess, WeberOptions
from custom_components.weber_connect.support import SupportJournal
from custom_components.weber_connect.weber_cloud import CloudConfig

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")

ADDRESS = "AA:BB:CC:DD:EE:FF"
_STRINGS_PATH = Path(__file__).resolve().parents[1] / "custom_components" / DOMAIN / "strings.json"


@pytest.fixture(autouse=True)
def mock_platform_bluetooth_dependencies() -> Generator[None]:
    """Keep config-flow tests independent of the runner's Bluetooth hardware."""

    with patch(
        "homeassistant.setup._async_process_dependencies",
        new=AsyncMock(return_value=[]),
    ):
        yield


async def _finish_progress(hass: Any, result: dict[str, Any]) -> dict[str, Any]:
    """Advance Home Assistant progress steps until the flow reaches a decision."""

    for _attempt in range(10):
        if result["type"] is not FlowResultType.SHOW_PROGRESS:
            return result
        await hass.async_block_till_done()
        result = await hass.config_entries.flow.async_configure(result["flow_id"])
    raise AssertionError("Config flow did not finish after 10 progress updates")


class FakeCloudClient:
    """Cloud registration double with no network access."""

    association_codes: ClassVar[list[str]] = []
    associated_appliance_id: ClassVar[str | None] = None
    events: ClassVar[list[str]] = []
    timeouts: ClassVar[list[float]] = []

    def __init__(self, config: object, *, timeout: float = 20.0) -> None:
        self.config = config
        self.timeout = timeout
        self.timeouts.append(timeout)
        self.authenticated = False

    def authenticate(self) -> str:
        self.authenticated = True
        self.events.append("cloud_registered")
        return "token"

    def close(self) -> None:
        return None

    def associated_appliances(self) -> list[dict[str, object]]:
        if self.associated_appliance_id is None:
            return []
        return [{"appliance_id": self.associated_appliance_id}]


class EventuallyAssociatedCloudClient(FakeCloudClient):
    """Cloud double that models Weber's delayed association propagation."""

    appliance_id: ClassVar[str] = ""
    checks: ClassVar[int] = 0

    def associated_appliances(self) -> list[dict[str, object]]:
        self.__class__.checks += 1
        if self.checks < 3:
            return []
        return [{"appliance_id": self.appliance_id}]


@pytest.mark.asyncio
async def test_user_flow_creates_private_companion_entry(hass: object) -> None:
    discovery = SimpleNamespace(
        address=ADDRESS,
        name="Weber Connect Hub",
        manufacturer_data={0x07C5: b"\x02\x01\x00"},
    )
    identity = CompanionIdentity(
        companion_id="11" * 16,
        public_key="33" * 64,
    )
    pairing = PairingResult(
        message_version=10,
        appliance_id="44" * 16,
    )
    pairing_started = asyncio.Event()
    allow_pairing = asyncio.Event()

    async def delayed_pairing(*_args: object, **_kwargs: object) -> PairingResult:
        FakeCloudClient.events.append("bluetooth_pairing")
        pairing_started.set()
        await allow_pairing.wait()
        FakeCloudClient.associated_appliance_id = pairing.appliance_id
        return pairing

    with (
        patch(
            "custom_components.weber_connect.config_flow.bluetooth.async_discovered_service_info",
            return_value=[discovery],
        ),
        patch(
            "custom_components.weber_connect.config_flow.generate_identity",
            return_value=identity,
        ),
        patch(
            "custom_components.weber_connect.config_flow.WeberCloudClient",
            FakeCloudClient,
        ),
        patch(
            "custom_components.weber_connect.config_flow.async_pair",
            side_effect=delayed_pairing,
        ),
    ):
        FakeCloudClient.association_codes.clear()
        FakeCloudClient.associated_appliance_id = None
        FakeCloudClient.events.clear()
        FakeCloudClient.timeouts.clear()
        result = await hass.config_entries.flow.async_init(  # type: ignore[attr-defined]
            DOMAIN,
            context={"source": config_entries.SOURCE_USER},
        )
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "user"

        result = await hass.config_entries.flow.async_configure(  # type: ignore[attr-defined]
            result["flow_id"],
            {CONF_ADDRESS: ADDRESS},
        )
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "confirm"

        result = await hass.config_entries.flow.async_configure(  # type: ignore[attr-defined]
            result["flow_id"],
            {},
        )
        assert result["type"] is FlowResultType.SHOW_PROGRESS

        await asyncio.sleep(0.05)
        if not pairing_started.is_set():
            result = await hass.config_entries.flow.async_configure(result["flow_id"])  # type: ignore[attr-defined]
        await asyncio.wait_for(pairing_started.wait(), timeout=1.0)
        allow_pairing.set()
        result = await _finish_progress(hass, result)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Weber Connect Hub"
    assert result["data"][CONF_COMPANION_ID] == identity.companion_id
    assert result["data"][CONF_APPLIANCE_ID] == pairing.appliance_id
    assert result["data"][CONF_CLOUD_PASSWORD]
    assert FakeCloudClient.association_codes == []
    assert FakeCloudClient.events[:2] == ["cloud_registered", "bluetooth_pairing"]
    assert FakeCloudClient.timeouts == [5.0, 5.0]


@pytest.mark.asyncio
async def test_user_flow_explains_when_no_hub_is_visible(hass: object) -> None:
    with patch(
        "custom_components.weber_connect.config_flow.bluetooth.async_discovered_service_info",
        return_value=[],
    ):
        result = await hass.config_entries.flow.async_init(  # type: ignore[attr-defined]
            DOMAIN,
            context={"source": config_entries.SOURCE_USER},
        )
    assert result["type"] is FlowResultType.MENU
    assert result["step_id"] == "no_devices"
    assert result["menu_options"] == ["search_again", "nearby_device", "support"]


@pytest.mark.asyncio
async def test_user_flow_waits_for_delayed_cloud_association() -> None:
    """A propagation race must finish automatically without blaming connectivity."""

    identity = CompanionIdentity(
        companion_id="11" * 16,
        public_key="33" * 64,
    )
    pairing = PairingResult(
        message_version=10,
        appliance_id="44" * 16,
    )
    EventuallyAssociatedCloudClient.appliance_id = pairing.appliance_id
    EventuallyAssociatedCloudClient.checks = 0

    class ImmediateHass:
        async def async_add_executor_job(
            self, target: Callable[..., object], *args: object
        ) -> object:
            return target(*args)

    flow = WeberConnectConfigFlow()
    flow.hass = ImmediateHass()  # type: ignore[assignment]
    flow._address = ADDRESS
    flow._identity = identity
    flow._pairing_result = pairing
    flow._cloud_config = CloudConfig.generate(identity.companion_id)

    with (
        patch(
            "custom_components.weber_connect.config_flow.WeberCloudClient",
            EventuallyAssociatedCloudClient,
        ),
        patch(
            "custom_components.weber_connect.config_flow.asyncio.sleep",
            new=AsyncMock(),
        ) as sleep,
        patch(
            "custom_components.weber_connect.config_flow._monotonic_time",
            side_effect=[0.0, 0.0, 10.0],
        ),
    ):
        result = await flow._async_cloud_setup()

    assert result[CONF_APPLIANCE_ID] == pairing.appliance_id
    assert EventuallyAssociatedCloudClient.checks == 3
    assert sleep.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", [None, transport.BleakOutOfConnectionSlotsError, transport.BleakError]
)
async def test_pairing_failure_waits_for_one_explicit_retry(hass: object, failure) -> None:
    discovery = SimpleNamespace(
        address=ADDRESS,
        name="Weber Connect Hub",
        manufacturer_data={0x07C5: b"\x01"},
    )
    identity = CompanionIdentity(
        companion_id="11" * 16,
        public_key="33" * 64,
    )
    pairing = PairingResult(
        message_version=10,
        appliance_id="44" * 16,
    )
    pairing_started = asyncio.Event()
    finish_first_attempt = asyncio.Event()
    attempt = 0

    async def controlled_pairing(*_args: object, **_kwargs: object) -> PairingResult:
        nonlocal attempt
        attempt += 1
        if attempt == 1:
            pairing_started.set()
            await finish_first_attempt.wait()
            if failure is not None:
                with (
                    patch.object(
                        transport, "_async_wait_for_device", AsyncMock(return_value=discovery)
                    ),
                    patch.object(transport, "establish_connection", side_effect=failure("busy")),
                ):
                    await transport._connect(hass, ADDRESS, max_attempts=3)
            raise WeberBluetoothError("The hub returned TIMED_OUT for pairing.")
        FakeCloudClient.associated_appliance_id = pairing.appliance_id
        return pairing

    pair = AsyncMock(side_effect=controlled_pairing)
    FakeCloudClient.associated_appliance_id = None
    with (
        patch(
            "custom_components.weber_connect.config_flow.bluetooth.async_discovered_service_info",
            return_value=[discovery],
        ),
        patch(
            "custom_components.weber_connect.config_flow.generate_identity",
            return_value=identity,
        ) as generate,
        patch(
            "custom_components.weber_connect.config_flow.WeberCloudClient",
            FakeCloudClient,
        ),
        patch(
            "custom_components.weber_connect.config_flow.async_pair",
            new=pair,
        ),
    ):
        result = await hass.config_entries.flow.async_init(  # type: ignore[attr-defined]
            DOMAIN,
            context={"source": config_entries.SOURCE_USER},
        )
        result = await hass.config_entries.flow.async_configure(  # type: ignore[attr-defined]
            result["flow_id"],
            {CONF_ADDRESS: ADDRESS},
        )
        result = await hass.config_entries.flow.async_configure(  # type: ignore[attr-defined]
            result["flow_id"],
            {},
        )
        assert result["type"] is FlowResultType.SHOW_PROGRESS

        await asyncio.sleep(0.05)
        if not pairing_started.is_set():
            result = await hass.config_entries.flow.async_configure(result["flow_id"])  # type: ignore[attr-defined]
        await asyncio.wait_for(pairing_started.wait(), timeout=1.0)
        finish_first_attempt.set()
        await hass.async_block_till_done()  # type: ignore[attr-defined]
        result = await hass.config_entries.flow.async_configure(  # type: ignore[attr-defined]
            result["flow_id"],
        )
        assert result["type"] is FlowResultType.MENU
        assert result["step_id"] == "pairing_failed"
        assert "retry_pairing" in result["menu_options"]
        if failure is not None:
            strings = json.loads(await hass.async_add_executor_job(_STRINGS_PATH.read_text))
            step = strings["config"]["step"]["pairing_failed"]
            rendered = step["description"].format(**result["description_placeholders"])
            assert "automatically" not in rendered
            assert step["menu_options"]["retry_pairing"] == "Retry pairing"
            assert "Retry pairing" in rendered
        await hass.async_block_till_done()
        assert pair.await_count == 1

        result = await hass.config_entries.flow.async_configure(  # type: ignore[attr-defined]
            result["flow_id"],
            {"next_step_id": "retry_pairing"},
        )
        result = await _finish_progress(hass, result)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert pair.await_count == 2
    generate.assert_called_once()


@pytest.mark.asyncio
async def test_options_flow_saves_and_reloads_through_home_assistant(hass: object) -> None:
    """Exercise the framework contract that previously raised a production HTTP 500."""

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={},
        options=WeberOptions().as_dict(),
        unique_id=ADDRESS,
    )
    entry.add_to_hass(hass)
    coordinator = SimpleNamespace(
        initial_state=lambda: {"source": "cloud", "connected": False},
        options=WeberOptions(),
        async_set_updated_data=Mock(),
        async_start=lambda: None,
        timer_lengths=AsyncMock(),
        data={},
        successful_updates=0,
        failed_updates=0,
        consecutive_failures=0,
        last_error=None,
        support_journal=SupportJournal(),
    )
    submitted = {
        CONF_PROBES: {"probe_name_1": "Brisket"},
        "controls": {},
    }

    with (
        patch(
            "custom_components.weber_connect.WeberCoordinator",
            return_value=coordinator,
        ),
        patch.object(
            hass.config_entries,  # type: ignore[attr-defined]
            "async_forward_entry_setups",
            new=AsyncMock(),
        ),
        patch.object(
            hass.config_entries,  # type: ignore[attr-defined]
            "async_reload",
            new=AsyncMock(return_value=True),
        ) as reload_entry,
    ):
        assert await async_setup_entry(hass, entry)  # type: ignore[arg-type]
        result = await hass.config_entries.options.async_init(entry.entry_id)  # type: ignore[attr-defined]
        assert result["type"] is FlowResultType.FORM

        result = await hass.config_entries.options.async_configure(  # type: ignore[attr-defined]
            result["flow_id"], submitted
        )
        await hass.async_block_till_done()  # type: ignore[attr-defined]

    assert result["type"] is FlowResultType.CREATE_ENTRY
    saved = WeberOptions.from_mapping(entry.options)
    assert saved.connection_mode is ConnectionMode.PHONE_AND_HOME_ASSISTANT
    assert saved.probe_name(1) == "Brisket"
    coordinator.async_set_updated_data.assert_called_once()
    reload_entry.assert_awaited_once_with(entry.entry_id)


@pytest.mark.parametrize(
    "source", [config_entries.SOURCE_REAUTH, config_entries.SOURCE_RECONFIGURE]
)
@pytest.mark.parametrize("wrong_hub", [False, True])
async def test_reauth_preserves_entry_and_requires_same_appliance(
    hass: Any, wrong_hub: bool, source: str
) -> None:
    """A completed pairing replaces credentials only for the original appliance."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Patio grill",
        unique_id=ADDRESS,
        data={
            CONF_ADDRESS: ADDRESS,
            CONF_APPLIANCE_ID: "44" * 16,
            CONF_COMPANION_ID: "old",
            CONF_CLOUD_PASSWORD: "old-password",
        },
        options=WeberOptions(probe_names=("Brisket", "", "", "Spare")).as_dict(),
    )
    entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, ADDRESS)}, name="Patio grill"
    )
    registered = er.async_get(hass).async_get_or_create(
        "sensor", DOMAIN, f"{ADDRESS}_probe_1_temperature", config_entry=entry, device_id=device.id
    )
    registered = er.async_get(hass).async_update_entity(registered.entity_id, name="Brisket")
    original_data, original_options = dict(entry.data), dict(entry.options)
    appliance = "55" * 16 if wrong_hub else "44" * 16
    FakeCloudClient.associated_appliance_id = appliance
    with (
        patch("custom_components.weber_connect.config_flow.WeberCloudClient", FakeCloudClient),
        patch(
            "custom_components.weber_connect.config_flow.async_pair",
            new=AsyncMock(return_value=PairingResult(message_version=10, appliance_id=appliance)),
        ),
        patch.object(
            hass.config_entries, "async_reload", new=AsyncMock(return_value=True)
        ) as reload,
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": source, "entry_id": entry.entry_id},
            data=dict(entry.data),
        )
        assert result["step_id"] == "reauth_confirm"
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
        assert result["step_id"] == "confirm"
        assert dict(entry.data) == original_data
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
        result = await _finish_progress(hass, result)
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == ("wrong_hub" if wrong_hub else f"{source}_successful")
    assert hass.config_entries.async_get_entry(entry.entry_id) is entry
    assert entry.title == "Patio grill" and entry.unique_id == ADDRESS
    assert dict(entry.options) == original_options
    assert er.async_get(hass).async_get(registered.entity_id) == registered
    assert dr.async_get(hass).async_get(device.id) == device
    if wrong_hub:
        assert dict(entry.data) == original_data
        reload.assert_not_called()
    else:
        assert entry.data[CONF_COMPANION_ID] != "old"
        reload.assert_awaited_once_with(entry.entry_id)


@pytest.mark.parametrize(
    "source", [config_entries.SOURCE_REAUTH, config_entries.SOURCE_RECONFIGURE]
)
async def test_cancel_reauth_keeps_original_configuration(hass: Any, source: str) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=ADDRESS,
        data={CONF_ADDRESS: ADDRESS, CONF_APPLIANCE_ID: "original"},
    )
    entry.add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": source, "entry_id": entry.entry_id},
        data=dict(entry.data),
    )
    hass.config_entries.flow.async_abort(result["flow_id"])
    assert hass.config_entries.async_get_entry(entry.entry_id) is entry
    assert entry.data[CONF_APPLIANCE_ID] == "original"


async def test_options_use_registered_slots_and_preserve_hidden_names(hass: Any) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=ADDRESS,
        data={},
        options=WeberOptions(probe_names=("", "", "Hidden", "Spare")).as_dict(),
    )
    entry.add_to_hass(hass)
    for number, suffix in ((4, "temperature"), (5, "reading_status"), (16, "temperature")):
        er.async_get(hass).async_get_or_create(
            "sensor", DOMAIN, f"{ADDRESS}_probe_{number}_{suffix}", config_entry=entry
        )
    result = await hass.config_entries.options.async_init(entry.entry_id)
    schema = result["data_schema"]
    validated = schema({CONF_PROBES: {}, "controls": {}})
    fields = schema.schema[CONF_PROBES].schema.schema
    suggested = {str(field): field.description["suggested_value"] for field in fields}
    assert suggested == {
        "probe_name_1": "",
        "probe_name_2": "",
        "probe_name_4": "Spare",
        "probe_name_5": "",
        "probe_name_16": "",
    }
    for path in (_STRINGS_PATH, _STRINGS_PATH.parent / "translations" / "en.json"):
        strings = json.loads(await hass.async_add_executor_job(path.read_text))
        labels = strings["options"]["step"]["init"]["sections"]["probes"]["data"]
        assert suggested.keys() <= labels.keys()
        for number in range(1, 17):
            assert labels[f"probe_name_{number}"] == f"Probe {number} nickname"
    assert validated[CONF_PROBES] == {}
    # Reported while the form is open, so the form never showed its name.
    er.async_get(hass).async_get_or_create(
        "sensor", DOMAIN, f"{ADDRESS}_probe_3_temperature", config_entry=entry
    )
    with patch.object(hass.config_entries, "async_reload", new=AsyncMock(return_value=True)):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {CONF_PROBES: {"probe_name_1": "Brisket"}, "controls": {}}
        )
        await hass.async_block_till_done()
    saved = WeberOptions.from_mapping(entry.options)
    assert saved.probe_names == ("Brisket", "", "Hidden", "")


@pytest.mark.parametrize(
    "stored", [{}, {"controls": None}, {"controls": {"access": "everything"}}, {"controls": {}}]
)
def test_an_upgrade_or_unreadable_choice_is_read_only(stored: Any) -> None:
    options = WeberOptions.from_mapping(stored)
    assert (options.control_access, options.burner_override) == (ControlAccess.READ_ONLY, False)


@pytest.mark.parametrize("override", [1, "true", None])
def test_only_a_clear_yes_turns_the_burner_override_on(override: Any) -> None:
    stored = {"controls": {"access": "grill", "burner_override": override}}
    assert not WeberOptions.from_mapping(stored).burner_override
    stored = {"controls": {"access": "controls", "burner_override": True}}
    assert not WeberOptions.from_mapping(stored).burner_override


async def test_risky_controls_need_each_warning_to_be_accepted(hass: Any) -> None:
    entry = MockConfigEntry(domain=DOMAIN, unique_id=ADDRESS, data={}, options={})
    entry.add_to_hass(hass)
    flow = hass.config_entries.options
    strings = json.loads(await hass.async_add_executor_job(_STRINGS_PATH.read_text))["options"]

    async def choose(access: str, *, override: bool) -> Any:
        result = await flow.async_init(entry.entry_id)
        choice = {"access": access, "burner_override": override}
        return await flow.async_configure(result["flow_id"], {CONF_PROBES: {}, "controls": choice})

    with patch.object(hass.config_entries, "async_reload", new=AsyncMock(return_value=True)):
        result = await choose("controls", override=True)
        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert not WeberOptions.from_mapping(entry.options).burner_override

        result = await choose("grill", override=True)
        for step in ("grill_warning", "burner_warning"):
            assert (result["type"], result["step_id"]) == (FlowResultType.FORM, step)
            assert strings["step"][step]["description"]
            result = await flow.async_configure(result["flow_id"], {"warning_read": False})
            assert (result["step_id"], result["errors"]) == (step, {"base": "warning_not_accepted"})
            assert set(result["errors"].values()) <= set(strings["error"])
            assert WeberOptions.from_mapping(entry.options).control_access is ControlAccess.CONTROLS
            result = await flow.async_configure(result["flow_id"], {"warning_read": True})
        assert result["type"] is FlowResultType.CREATE_ENTRY
        saved = WeberOptions.from_mapping(entry.options)
        assert (saved.control_access, saved.burner_override) == (ControlAccess.GRILL, True)

        # Already accepted, so saving again or turning things off asks nothing.
        for access, override in (("grill", True), ("read_only", True)):
            result = await choose(access, override=override)
            assert result["type"] is FlowResultType.CREATE_ENTRY
        assert WeberOptions.from_mapping(entry.options) == WeberOptions()


@pytest.mark.parametrize(
    "source", [config_entries.SOURCE_REAUTH, config_entries.SOURCE_RECONFIGURE]
)
async def test_reauth_retry_stays_locked_to_original_hub(hass: Any, source: str) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=ADDRESS,
        data={CONF_ADDRESS: ADDRESS, CONF_APPLIANCE_ID: "original"},
    )
    entry.add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": source, "entry_id": entry.entry_id},
        data=dict(entry.data),
    )
    flow = hass.config_entries.flow._progress[result["flow_id"]]
    menu = await flow.async_step_pairing_failed()
    assert menu["menu_options"] == ["retry_pairing", "start_over", "support"]
    strings = json.loads(await hass.async_add_executor_job(_STRINGS_PATH.read_text))
    labels = strings["config"]["step"]["pairing_failed"]["menu_options"]
    assert all(labels.get(option) for option in menu["menu_options"])
    for retry in (flow.async_step_start_over, flow.async_step_choose_hub):
        result = await retry()
        assert result["step_id"] == "reauth_confirm"
        assert flow._address == ADDRESS
        assert flow._identity is None
    hass.config_entries.flow.async_abort(flow.flow_id)


@pytest.mark.parametrize(
    "first_source", [config_entries.SOURCE_REAUTH, config_entries.SOURCE_RECONFIGURE]
)
async def test_replacement_flows_cannot_pair_concurrently(hass: Any, first_source: str) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=ADDRESS,
        data={CONF_ADDRESS: ADDRESS, CONF_APPLIANCE_ID: "original"},
    )
    entry.add_to_hass(hass)
    first = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": first_source, "entry_id": entry.entry_id},
        data=dict(entry.data),
    )
    second_source = (
        config_entries.SOURCE_RECONFIGURE
        if first_source == config_entries.SOURCE_REAUTH
        else config_entries.SOURCE_REAUTH
    )
    second = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": second_source, "entry_id": entry.entry_id},
        data=dict(entry.data),
    )
    assert second["type"] is FlowResultType.ABORT
    assert second["reason"] == "already_in_progress"
    assert dict(entry.data) == {CONF_ADDRESS: ADDRESS, CONF_APPLIANCE_ID: "original"}
    hass.config_entries.flow.async_abort(first["flow_id"])
