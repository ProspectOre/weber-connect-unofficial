"""Native setup and settings for Weber Connect Unofficial."""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Collection, Coroutine
from typing import Any, cast

# HA aliases voluptuous to Probatio on newer cores. Cast only at the flow
# API boundary: mypy cannot see that alias; runtime schema validation is unchanged.
import voluptuous as vol
from home_assistant_bluetooth import BluetoothServiceInfoBleak
from homeassistant import config_entries
from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigFlowResult
from homeassistant.const import CONF_ADDRESS
from homeassistant.data_entry_flow import section
from homeassistant.helpers.selector import (
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)

from .bluetooth import (
    WeberBluetoothError,
    async_pair,
    async_pair_silabs,
    async_qualify_gatt,
    generate_identity,
)
from .const import (
    CONF_APPLIANCE_ID,
    CONF_BURNER_OVERRIDE,
    CONF_CAPABILITIES,
    CONF_CLOUD_PASSWORD,
    CONF_COMPANION_ID,
    CONF_CONTROL_ACCESS,
    CONF_CONTROLS,
    CONF_MANUFACTURER_ID,
    CONF_MANUFACTURER_SCHEMA,
    CONF_MESSAGE_VERSION,
    CONF_MODEL_ID,
    CONF_PAIRING_KEY_REF,
    CONF_PROBE_NAME_PREFIX,
    CONF_PROBES,
    CONF_TRANSPORT_FAMILY,
    CONF_VERIFY_GATT_FAMILY,
    DOMAIN,
)
from .entity import known_probe_numbers
from .models import CompanionIdentity, PairingResult, ServiceListSummary
from .options import ControlAccess, WeberOptions
from .pairing_storage import PairingKeyStore
from .protocol_adapters import ProtocolQualificationRequired, adapter_for
from .silabs_pairing import SiLabsPairingResult
from .silabs_secure import SiLabsSigningKeys
from .support import (
    SupportEvent,
    SupportJournal,
    bluetooth_summary,
    remember_pairing_service_list,
    report_placeholders,
    start_pairing_service_lists,
    support_report,
)
from .transport_family import (
    Qualification,
    TransportEvidence,
    TransportFamily,
    classify_discovery,
)
from .weber_cloud import (
    CloudConfig,
    WeberCloudClient,
    WeberCloudError,
    resolve_associated_appliance_id,
)

_LOGGER = logging.getLogger(__name__)

_CLOUD_ASSOCIATION_MAX_WAIT = 300.0
_CLOUD_ASSOCIATION_POLL_INTERVAL = 10.0
_CLOUD_PROGRESS_REFRESH_INTERVAL = 1.0
_CLOUD_REQUEST_TIMEOUT = 5.0
_CHECK_NEARBY = "check_nearby"
CONF_WARNING_READ = "warning_read"
_REPAIR_SOURCES = (config_entries.SOURCE_REAUTH, config_entries.SOURCE_RECONFIGURE)


class WeberCloudAssociationPending(WeberCloudError):
    """The generated companion is valid but the hub is not associated with it."""


def _monotonic_time() -> float:
    """Return event-loop time through one testable boundary."""

    return asyncio.get_running_loop().time()


class WeberConnectConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Discover and pair one Weber Connect hub."""

    VERSION = 1

    def __init__(self) -> None:
        super().__init__()
        self._address: str | None = None
        self._name = "Weber Connect Hub"
        self._connection_path = "Home Assistant Bluetooth"
        self._transport_evidence: TransportEvidence | None = None
        self._qualification_reason = "The Bluetooth controller could not be qualified."
        self._identity: CompanionIdentity | None = None
        self._silabs_signing_keys: SiLabsSigningKeys | None = None
        self._cloud_config: CloudConfig | None = None
        self._pairing_result: PairingResult | None = None
        self._pairing_failure_reason = "The pairing connection ended before setup finished."
        self._cloud_prepare_task: asyncio.Task[None] | None = None
        self._pairing_task: asyncio.Task[PairingResult] | None = None
        self._cloud_task: asyncio.Task[dict[str, Any]] | None = None
        self._cloud_progress_task: asyncio.Task[None] | None = None
        self._cloud_deadline: float | None = None
        self._entry_data: dict[str, Any] | None = None
        self._support_journal = SupportJournal()
        self._support_return = "no_devices"
        self._support_snapshot: dict[str, Any] = {}
        self._pairing_bluetooth: dict[str, Any] | None = None
        self._support_menu_options: list[str] = []
        self._support_error_placeholders: dict[str, str] | None = None

    async def async_step_reauth(self, entry_data: dict[str, Any]) -> ConfigFlowResult:
        """Pair a replacement companion for the same entry and physical hub."""

        return await self._async_begin_repair()

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Let the owner replace a connection without deleting a healthy entry."""

        return await self._async_begin_repair()

    def _get_repair_entry(self) -> config_entries.ConfigEntry:
        """Resolve the entry through Home Assistant's source-specific guard."""

        if self.source == config_entries.SOURCE_RECONFIGURE:
            return self._get_reconfigure_entry()
        return self._get_reauth_entry()

    async def _async_begin_repair(self) -> ConfigFlowResult:
        """Lock either replacement flow to its original hub."""

        entry = self._get_repair_entry()
        if self._async_in_progress(
            include_uninitialized=True, match_context={"entry_id": entry.entry_id}
        ):
            return self.async_abort(reason="already_in_progress")
        self._address = str(entry.data[CONF_ADDRESS])
        self._name = entry.title
        try:
            family = TransportFamily(entry.data.get(CONF_TRANSPORT_FAMILY, TransportFamily.SABER))
        except ValueError:
            family = TransportFamily.UNKNOWN
        verify_gatt_family = entry.data.get(CONF_VERIFY_GATT_FAMILY) is True
        qualification = (
            Qualification.PAIRING_READY
            if family is TransportFamily.SABER
            else Qualification.UNKNOWN_CONTROLLER
        )
        if family is TransportFamily.SILABS_APPLIANCE or (
            family is TransportFamily.SABER and verify_gatt_family
        ):
            qualification = Qualification.NEEDS_GATT
        self._transport_evidence = TransportEvidence(
            family=family,
            qualification=qualification,
            company_id=entry.data.get(CONF_MANUFACTURER_ID),
            schema=entry.data.get(CONF_MANUFACTURER_SCHEMA),
            model_id=entry.data.get(CONF_MODEL_ID),
            verify_gatt_family=verify_gatt_family,
        )
        if not verify_gatt_family:
            try:
                visible = bluetooth.async_discovered_service_info(self.hass, connectable=True)
            except RuntimeError:
                # Bluetooth may still be starting. Keep the stored fallback.
                visible = []
            for discovered in visible:
                if discovered.address != self._address or not getattr(
                    discovered, "connectable", True
                ):
                    continue
                current_evidence = classify_discovery(discovered)
                if current_evidence is not None and (
                    current_evidence.company_id is not None or family is TransportFamily.UNKNOWN
                ):
                    self._transport_evidence = current_evidence
                    break
        await self.async_set_unique_id(entry.unique_id)
        self.context["title_placeholders"] = {"name": self._name}
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            return await self.async_step_confirm()
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=cast(Any, vol.Schema({})),
            description_placeholders={"name": self._name},
        )

    async def async_step_bluetooth(
        self, discovery_info: BluetoothServiceInfoBleak
    ) -> ConfigFlowResult:
        """Use the same candidate evidence for automatic and manual setup."""
        evidence = classify_discovery(discovery_info)
        if evidence is None or not getattr(discovery_info, "connectable", True):
            return self.async_abort(reason="not_supported")
        return await self._select_controller(discovery_info, evidence)

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """List recognized candidates and offer a check for an unlisted device."""
        if user_input is not None and user_input[CONF_ADDRESS] == _CHECK_NEARBY:
            return await self.async_step_nearby_device()
        return await self._choose_controller(user_input, nearby=False)

    async def async_step_nearby_device(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Inspect a device chosen by the user even without discovery hints."""
        if self.source in _REPAIR_SOURCES:
            return await self._async_begin_repair()
        return await self._choose_controller(user_input, nearby=True)

    async def _choose_controller(
        self, user_input: dict[str, Any] | None, *, nearby: bool
    ) -> ConfigFlowResult:
        candidates = {}
        for info in bluetooth.async_discovered_service_info(self.hass, connectable=True):
            if not getattr(info, "connectable", True):
                continue
            evidence = classify_discovery(info, selected_by_user=nearby)
            if evidence is not None:
                candidates[info.address] = (info, evidence)
        if user_input is not None:
            selected = candidates.get(user_input[CONF_ADDRESS])
            if selected is not None:
                return await self._select_controller(*selected)
            # A scanner can expire an advertisement between listing and
            # submission. Rebuild choices without carrying the previous identity.
            self._reset_setup()
        if not candidates:
            return await self.async_step_no_devices()
        choices = {
            address: self._discovery_label(info) for address, (info, _) in candidates.items()
        }
        if not nearby:
            choices[_CHECK_NEARBY] = "Check a nearby Bluetooth device"
        return self.async_show_form(
            step_id="nearby_device" if nearby else "user",
            data_schema=cast(Any, vol.Schema({vol.Required(CONF_ADDRESS): vol.In(choices)})),
        )

    async def _select_controller(
        self, info: BluetoothServiceInfoBleak, evidence: TransportEvidence
    ) -> ConfigFlowResult:
        await self.async_set_unique_id(info.address)
        self._abort_if_unique_id_configured()
        self._reset_setup()
        self._address = info.address
        self._name = info.name or "Bluetooth device"
        self._transport_evidence = evidence
        self._connection_path = self._discovery_path(info)
        self.context["title_placeholders"] = {"name": self._name}
        return await self.async_step_confirm()

    def _discovery_label(self, info: Any) -> str:
        """Describe the hub and the Home Assistant path that can reach it."""

        name = info.name or f"Bluetooth device ({info.address})"
        scanner_name = self._discovery_path(info)
        if scanner_name == "Home Assistant Bluetooth":
            return name
        if scanner_name and scanner_name.lower() not in name.lower():
            return f"{name} · via {scanner_name}"
        return name

    def _discovery_path(self, info: Any) -> str:
        """Return the adapter or proxy currently reporting the hub."""

        source = str(getattr(info, "source", "") or "")
        if source:
            scanner = bluetooth.async_scanner_by_source(self.hass, source)
            scanner_name = str(getattr(scanner, "name", "") or "").strip()
            if scanner_name:
                return scanner_name
        return "Home Assistant Bluetooth"

    async def async_step_no_devices(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Keep setup recoverable when the hub is temporarily out of range."""

        return self._show_error_menu(
            step_id="no_devices",
            menu_options=["search_again", "nearby_device"],
        )

    async def async_step_search_again(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Run discovery again."""

        return await self.async_step_user()

    async def async_step_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Explain the one physical setup action."""

        if self._address is None:
            return await self.async_step_no_devices()
        if user_input is not None:
            evidence = self._transport_evidence
            if evidence is None:
                evidence = TransportEvidence(
                    TransportFamily.UNKNOWN, Qualification.UNKNOWN_CONTROLLER
                )
            if evidence.qualification is Qualification.NEEDS_GATT:
                try:
                    evidence = await async_qualify_gatt(self.hass, self._address, evidence)
                except WeberBluetoothError as err:
                    self._qualification_reason = str(err)
                    return await self.async_step_protocol_qualification()
                self._transport_evidence = evidence
            try:
                adapter_for(evidence).require_pairing_support(evidence)
            except ProtocolQualificationRequired as err:
                self._qualification_reason = str(err)
                return await self.async_step_protocol_qualification()
            return await self.async_step_preparing()
        return self.async_show_form(
            step_id="confirm",
            description_placeholders={
                "name": self._name,
                "path": self._connection_path,
            },
        )

    async def async_step_protocol_qualification(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Stop before cloud registration or BLE writes for unverified families."""

        return self._show_error_menu(
            step_id="protocol_qualification",
            menu_options=["start_over"]
            if self.source in (config_entries.SOURCE_REAUTH, config_entries.SOURCE_RECONFIGURE)
            else ["choose_hub"],
            description_placeholders={"reason": self._qualification_reason},
        )

    def _start_cloud_preparation(self) -> None:
        """Register the private companion before presenting it to the hub."""

        if self._cloud_prepare_task is not None:
            return
        if self._identity is None:
            self._identity = generate_identity()
            if (
                self._transport_evidence is not None
                and self._transport_evidence.family is TransportFamily.SILABS_APPLIANCE
            ):
                self._silabs_signing_keys = SiLabsSigningKeys.generate()
                self._identity = CompanionIdentity(
                    self._identity.companion_id, self._silabs_signing_keys.public_key.hex()
                )
        if self._cloud_config is None:
            self._cloud_config = CloudConfig.generate(self._identity.companion_id)
        self._support_journal.record(SupportEvent.PREPARING)
        self._cloud_prepare_task = self.hass.async_create_task(
            self._async_prepare_cloud_companion()
        )

    async def _async_prepare_cloud_companion(self) -> None:
        """Create the cloud device before the hub publishes its association."""

        if self._cloud_config is None:
            raise WeberCloudError("The private cloud companion was not generated.")
        cloud_client = WeberCloudClient(
            self._cloud_config,
            timeout=_CLOUD_REQUEST_TIMEOUT,
        )
        try:
            await self.hass.async_add_executor_job(cloud_client.authenticate)
        finally:
            await self.hass.async_add_executor_job(cloud_client.close)

    async def async_step_preparing(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Register the private companion before starting Bluetooth pairing."""

        self._start_cloud_preparation()
        task = self._cloud_prepare_task
        if task is None:
            return self.async_show_progress_done(next_step_id="setup_failed")
        if not task.done():
            return self.async_show_progress(
                step_id="preparing",
                progress_action="preparing_companion",
                progress_task=task,
            )
        try:
            await task
        except WeberCloudError as err:
            self._support_journal.record(SupportEvent.FAILED, err)
            _LOGGER.warning("Could not prepare the Weber cloud companion: %s", err)
            self._cloud_prepare_task = None
            return self.async_show_progress_done(next_step_id="cloud_preparation_failed")
        except Exception as err:
            self._support_journal.record(SupportEvent.FAILED, err)
            _LOGGER.exception("Unexpected Weber companion preparation failure")
            self._cloud_prepare_task = None
            return self.async_show_progress_done(next_step_id="setup_failed")
        self._cloud_prepare_task = None
        return self.async_show_progress_done(next_step_id="pairing")

    def _start_pairing(self) -> None:
        """Start one pairing attempt while preserving the generated identity."""

        if self._pairing_task is not None:
            return
        if self._address is None:
            raise WeberBluetoothError("The Weber hub is no longer visible.")
        if self._identity is None or self._cloud_config is None:
            raise WeberBluetoothError("The private Weber companion is not ready.")
        evidence = self._transport_evidence
        if evidence is None:
            raise WeberBluetoothError("Bluetooth controller evidence is missing.")
        try:
            adapter_for(evidence).require_pairing_support(evidence)
        except ProtocolQualificationRequired as err:
            raise WeberBluetoothError(str(err)) from err
        self._pairing_bluetooth = {
            **bluetooth_summary(self.hass, self._address, source=None),
            "captured_at": "pairing_attempt_start",
        }

        def record_connected_path(source: str | None) -> None:
            """Refresh diagnostics from the scanner that established GATT."""

            self._pairing_bluetooth = {
                **bluetooth_summary(self.hass, self._address, source),
                "captured_at": "pairing_attempt_connected",
            }

        address = self._address
        start_pairing_service_lists(self.hass, address)

        def record_service_list(summary: ServiceListSummary) -> None:
            """Keep the list for this report and for diagnostics after success."""

            self._support_journal.record_service_list(summary)
            remember_pairing_service_list(self.hass, address, summary)

        self._support_journal.record(SupportEvent.CONNECTING)
        pairing: Coroutine[Any, Any, PairingResult]
        if evidence.family is TransportFamily.SILABS_APPLIANCE:
            if self._silabs_signing_keys is None:
                raise WeberBluetoothError("The SiLabs signing identity is missing.")
            pairing = async_pair_silabs(
                self.hass,
                self._address,
                self._identity,
                self._silabs_signing_keys,
                progress_callback=self._support_journal.record,
                connection_callback=record_connected_path,
                service_list_callback=record_service_list,
                verify_gatt_family=evidence.verify_gatt_family,
            )
        else:
            pairing = async_pair(
                self.hass,
                self._address,
                self._identity,
                progress_callback=self._support_journal.record,
                connection_callback=record_connected_path,
                service_list_callback=record_service_list,
                verify_gatt_family=evidence.verify_gatt_family,
            )
        self._pairing_task = self.hass.async_create_task(pairing)

    async def async_step_pairing(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Wait only for approval on the hub."""

        try:
            self._start_pairing()
        except WeberBluetoothError as err:
            self._support_journal.record(SupportEvent.FAILED, err)
            self._pairing_failure_reason = str(err)
            return self.async_show_progress_done(next_step_id="pairing_failed")
        task = self._pairing_task
        if task is None:
            self._pairing_failure_reason = "Home Assistant could not start the pairing connection."
            return self.async_show_progress_done(next_step_id="pairing_failed")
        if not task.done():
            return self.async_show_progress(
                step_id="pairing",
                progress_action="approve_hub",
                description_placeholders={
                    "name": self._name,
                    "path": self._connection_path,
                },
                progress_task=task,
            )
        try:
            self._pairing_result = await task
        except WeberBluetoothError as err:
            self._support_journal.record(SupportEvent.FAILED, err)
            _LOGGER.warning("Weber hub pairing was not completed: %s", err)
            self._pairing_failure_reason = str(err)
            self._pairing_task = None
            return self.async_show_progress_done(next_step_id="pairing_failed")
        except Exception as err:
            self._support_journal.record(SupportEvent.FAILED, err)
            _LOGGER.exception("Unexpected Weber pairing failure")
            self._pairing_task = None
            return self.async_show_progress_done(next_step_id="setup_failed")
        self._pairing_task = None
        return self.async_show_progress_done(next_step_id="cloud")

    def _start_cloud_setup(self) -> None:
        """Start cloud association after physical pairing has completed."""

        if self._cloud_task is None:
            self._cloud_deadline = _monotonic_time() + _CLOUD_ASSOCIATION_MAX_WAIT
            self._support_journal.record(SupportEvent.CLOUD)
            self._cloud_task = self.hass.async_create_task(self._async_cloud_setup())

    def _cloud_time_remaining(self) -> str:
        """Format the cloud deadline for the progress screen."""

        deadline = self._cloud_deadline
        if deadline is None:
            seconds = int(_CLOUD_ASSOCIATION_MAX_WAIT)
        else:
            seconds = max(0, math.ceil(deadline - _monotonic_time()))
        minutes, remainder = divmod(seconds, 60)
        return f"{minutes}:{remainder:02d}"

    async def _async_wait_for_cloud_progress(self, delay: float) -> None:
        """Wait for either cloud completion or the next countdown redraw."""

        cloud_task = self._cloud_task
        if cloud_task is None:
            return
        await asyncio.wait({cloud_task}, timeout=delay)

    def _cloud_progress_tick(self) -> asyncio.Task[None]:
        """Return a short task that makes Home Assistant redraw the countdown."""

        task = self._cloud_progress_task
        if task is None or task.done():
            delay = _CLOUD_PROGRESS_REFRESH_INTERVAL
            if self._cloud_deadline is not None:
                delay = min(delay, max(0.0, self._cloud_deadline - _monotonic_time()))
            task = self.hass.async_create_task(self._async_wait_for_cloud_progress(delay))
            self._cloud_progress_task = task
        return task

    async def _async_cloud_setup(self) -> dict[str, Any]:
        """Register the generated companion and return durable entry data."""

        if self._address is None or self._identity is None or self._pairing_result is None:
            raise WeberCloudError("Physical pairing did not finish.")
        if self._cloud_config is None:
            raise WeberCloudError("The private cloud companion was not prepared.")
        deadline = self._cloud_deadline
        if deadline is None:
            deadline = _monotonic_time() + _CLOUD_ASSOCIATION_MAX_WAIT

        result = self._pairing_result
        cloud_client = WeberCloudClient(
            self._cloud_config,
            timeout=_CLOUD_REQUEST_TIMEOUT,
        )
        try:
            await self.hass.async_add_executor_job(cloud_client.authenticate)
            appliances = await self.hass.async_add_executor_job(cloud_client.associated_appliances)
            associated = resolve_associated_appliance_id(appliances, result.appliance_id)
            if associated is None:
                associated = await self._async_wait_for_cloud_association(
                    cloud_client,
                    result.appliance_id,
                    deadline=deadline,
                )
            if associated is None:
                raise WeberCloudAssociationPending(
                    "Weber's online service has not finished registering the hub."
                )
        finally:
            await self.hass.async_add_executor_job(cloud_client.close)

        entry_data = {
            CONF_ADDRESS: self._address,
            CONF_COMPANION_ID: self._identity.companion_id,
            CONF_MESSAGE_VERSION: result.message_version,
            CONF_APPLIANCE_ID: result.appliance_id,
            CONF_CLOUD_PASSWORD: self._cloud_config.device_password,
        }
        evidence = self._transport_evidence
        if evidence is not None:
            entry_data[CONF_TRANSPORT_FAMILY] = evidence.family.value
            if evidence.verify_gatt_family:
                entry_data[CONF_VERIFY_GATT_FAMILY] = True
            if evidence.company_id is not None:
                entry_data[CONF_MANUFACTURER_ID] = evidence.company_id
            if evidence.schema is not None:
                entry_data[CONF_MANUFACTURER_SCHEMA] = evidence.schema
            if evidence.model_id is not None:
                entry_data[CONF_MODEL_ID] = evidence.model_id
        return entry_data

    async def _async_wait_for_cloud_association(
        self,
        cloud_client: WeberCloudClient,
        appliance_id: str,
        *,
        deadline: float,
    ) -> str | None:
        """Poll Weber without exceeding the setup's wall-clock deadline."""

        while (remaining := deadline - _monotonic_time()) > _CLOUD_REQUEST_TIMEOUT:
            delay = min(
                _CLOUD_ASSOCIATION_POLL_INTERVAL,
                remaining - _CLOUD_REQUEST_TIMEOUT,
            )
            await asyncio.sleep(delay)
            appliances = await self.hass.async_add_executor_job(cloud_client.associated_appliances)
            associated = resolve_associated_appliance_id(appliances, appliance_id)
            if associated is not None:
                return associated
        return None

    async def async_step_cloud(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Finish setup without showing Bluetooth approval instructions."""

        self._start_cloud_setup()
        task = self._cloud_task
        if task is None:
            return self.async_show_progress_done(next_step_id="setup_failed")
        if not task.done():
            return self.async_show_progress(
                step_id="cloud",
                progress_action="finishing_setup",
                description_placeholders={
                    "remaining": self._cloud_time_remaining(),
                },
                progress_task=self._cloud_progress_tick(),
            )
        self._cloud_progress_task = None
        try:
            self._entry_data = await task
        except WeberCloudAssociationPending as err:
            self._support_journal.record(SupportEvent.FAILED, err)
            _LOGGER.warning("Weber setup is waiting for hub association: %s", err)
            self._cloud_task = None
            self._cloud_progress_task = None
            self._cloud_deadline = None
            return self.async_show_progress_done(next_step_id="cloud_not_linked")
        except WeberCloudError as err:
            self._support_journal.record(SupportEvent.FAILED, err)
            _LOGGER.warning("Weber setup could not finish: %s", err)
            self._cloud_task = None
            self._cloud_progress_task = None
            self._cloud_deadline = None
            return self.async_show_progress_done(next_step_id="cloud_unavailable")
        except Exception as err:
            self._support_journal.record(SupportEvent.FAILED, err)
            _LOGGER.exception("Unexpected Weber setup failure")
            self._cloud_task = None
            self._cloud_progress_task = None
            self._cloud_deadline = None
            return self.async_show_progress_done(next_step_id="setup_failed")
        self._cloud_task = None
        self._cloud_deadline = None
        return self.async_show_progress_done(next_step_id="complete")

    async def async_step_pairing_failed(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Offer explicit recovery after physical approval times out."""

        return self._show_error_menu(
            step_id="pairing_failed",
            menu_options=["retry_pairing", "start_over"]
            if self.source in (config_entries.SOURCE_REAUTH, config_entries.SOURCE_RECONFIGURE)
            else ["retry_pairing", "choose_hub"],
            description_placeholders={"reason": self._pairing_failure_reason},
        )

    async def async_step_cloud_preparation_failed(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Explain that setup stopped before contacting the hub."""

        return self._show_error_menu(
            step_id="cloud_preparation_failed",
            menu_options=["retry_preparation", "start_over"],
        )

    async def async_step_retry_preparation(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Retry cloud registration without changing the private identity."""

        self._cloud_prepare_task = None
        return await self.async_step_preparing()

    async def async_step_retry_pairing(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Retry physical pairing with the same generated identity."""

        self._pairing_task = None
        self._pairing_failure_reason = "The pairing connection ended before setup finished."
        return await self.async_step_pairing()

    async def async_step_cloud_not_linked(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Explain that Weber has not associated the new companion."""

        return self._show_error_menu(
            step_id="cloud_not_linked",
            menu_options=["retry_cloud", "start_over"],
        )

    async def async_step_cloud_unavailable(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Explain a network or Weber Cloud failure separately."""

        return self._show_error_menu(
            step_id="cloud_unavailable",
            menu_options=["retry_cloud", "start_over"],
        )

    async def async_step_retry_cloud(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Retry only the final online setup phase."""

        self._cloud_task = None
        self._cloud_progress_task = None
        self._cloud_deadline = None
        return await self.async_step_cloud()

    async def async_step_setup_failed(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Recover cleanly from an unexpected setup failure."""

        return self._show_error_menu(
            step_id="setup_failed",
            menu_options=["start_over"],
        )

    def _show_error_menu(
        self,
        *,
        step_id: str,
        menu_options: list[str],
        description_placeholders: dict[str, str] | None = None,
    ) -> ConfigFlowResult:
        """Snapshot the failure before a retry can replace its evidence."""

        self._support_return = step_id
        self._support_snapshot = support_report(stage=step_id, journal=self._support_journal)
        self._support_snapshot["bluetooth"] = (
            dict(self._pairing_bluetooth)
            if self._pairing_bluetooth is not None
            else {**bluetooth_summary(self.hass, self._address), "captured_at": "error_screen"}
        )
        self._support_snapshot["pairing_complete"] = self._pairing_result is not None
        self._support_snapshot["message_version"] = (
            self._pairing_result.message_version if self._pairing_result is not None else None
        )
        evidence = self._transport_evidence
        self._support_snapshot["protocol"] = (
            {
                "family": evidence.family.value,
                "qualification": evidence.qualification.value,
                "manufacturer_id": evidence.company_id,
                "manufacturer_schema": evidence.schema,
                "model_id": evidence.model_id,
            }
            if evidence is not None
            else None
        )
        if evidence is not None and evidence.gatt_markers is not None:
            self._support_snapshot["protocol"]["gatt_markers"] = list(evidence.gatt_markers)
        self._support_menu_options = [*menu_options, "support"]
        self._support_error_placeholders = description_placeholders
        return self.async_show_menu(
            step_id=step_id,
            menu_options=self._support_menu_options,
            description_placeholders=description_placeholders,
        )

    async def async_step_support(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Let users review or copy a report without restarting their attempt."""

        return self.async_show_menu(
            step_id="support",
            menu_options=["return_to_error"],
            description_placeholders=report_placeholders(self._support_snapshot),
        )

    async def async_step_return_to_error(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Return without creating a companion or restarting any network task."""

        return self.async_show_menu(
            step_id=self._support_return,
            menu_options=self._support_menu_options,
            description_placeholders=self._support_error_placeholders,
        )

    async def async_step_choose_hub(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Return to discovery without leaving a dead-end flow."""

        self._reset_setup()
        if self.source in _REPAIR_SOURCES:
            return await self._async_begin_repair()
        return await self.async_step_user()

    async def async_step_start_over(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Restart discovery and generate a fresh identity on the next attempt."""

        self._reset_setup()
        if self.source in _REPAIR_SOURCES:
            return await self._async_begin_repair()
        return await self.async_step_user()

    def _reset_setup(self) -> None:
        """Reset transient flow state without touching configured entries."""

        self._cancel_pending_tasks()
        self._address = None
        self._name = "Weber Connect Hub"
        self._connection_path = "Home Assistant Bluetooth"
        self._transport_evidence = None
        self._qualification_reason = "The Bluetooth controller could not be qualified."
        self._identity = None
        self._silabs_signing_keys = None
        self._cloud_config = None
        self._pairing_result = None
        self._support_journal = SupportJournal()
        self._support_snapshot = {}
        self._pairing_bluetooth = None
        self._pairing_task = None
        self._cloud_prepare_task = None
        self._cloud_task = None
        self._cloud_progress_task = None
        self._cloud_deadline = None
        self._entry_data = None

    def _cancel_pending_tasks(self) -> None:
        """Cancel every task privately owned by this config flow."""

        for task in (
            self._cloud_prepare_task,
            self._pairing_task,
            self._cloud_task,
            self._cloud_progress_task,
        ):
            if task is not None and not task.done():
                task.cancel()

    def async_remove(self) -> None:
        """Cancel private work when Home Assistant removes an unfinished flow."""

        self._cancel_pending_tasks()
        self._silabs_signing_keys = None

    async def async_step_complete(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Create the entry after both setup phases succeed."""

        if self._entry_data is None:
            return await self.async_step_setup_failed()
        if self.source in _REPAIR_SOURCES:
            entry = self._get_repair_entry()
            if self._entry_data[CONF_ADDRESS] != entry.data[CONF_ADDRESS] or self._entry_data.get(
                CONF_APPLIANCE_ID
            ) != entry.data.get(CONF_APPLIANCE_ID):
                return self.async_abort(
                    reason="wrong_hub",
                    description_placeholders=report_placeholders(
                        support_report(stage="wrong_hub", journal=self._support_journal)
                    ),
                )
            if not await self._async_save_pairing_keys():
                return await self.async_step_setup_failed()
            previous_ref = entry.data.get(CONF_PAIRING_KEY_REF)
            replacement = dict(entry.data)
            if previous_ref and CONF_PAIRING_KEY_REF not in self._entry_data:
                replacement.pop(CONF_PAIRING_KEY_REF)
                replacement.pop(CONF_CAPABILITIES, None)
            replacement.update(self._entry_data)
            result = self.async_update_reload_and_abort(entry, data=replacement)
            if previous_ref and previous_ref != self._entry_data.get(CONF_PAIRING_KEY_REF):
                try:
                    await PairingKeyStore(self.hass, previous_ref).async_remove()
                except Exception:
                    _LOGGER.warning("The retired SiLabs pairing record could not be removed.")
            return result
        if not await self._async_save_pairing_keys():
            return await self.async_step_setup_failed()
        return self.async_create_entry(title=self._name, data=self._entry_data)

    async def _async_save_pairing_keys(self) -> bool:
        result = self._pairing_result
        if not isinstance(result, SiLabsPairingResult):
            return True
        if self._entry_data is None:
            return False
        reference = result.credentials.companion_id.hex()
        try:
            await PairingKeyStore(self.hass, reference).async_save(result.credentials)
        except Exception:
            _LOGGER.error("Confirmed SiLabs pairing keys could not be saved privately.")
            return False
        self._entry_data[CONF_PAIRING_KEY_REF] = reference
        self._entry_data[CONF_CAPABILITIES] = result.capabilities
        return True

    @staticmethod
    def async_get_options_flow(config_entry: config_entries.ConfigEntry) -> OptionsFlow:
        return OptionsFlow()


class OptionsFlow(config_entries.OptionsFlowWithReload):
    """Present a small set of user-facing settings in native sections."""

    _settings: dict[str, Any]
    _warnings: list[str]
    _shown_probes: Collection[int] = ()

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        current = WeberOptions.from_mapping(self.config_entry.options).as_dict()
        probes = current[CONF_PROBES]
        if user_input is not None:
            # A cleared field is left out of the answer. Keep the names of probes that
            # the form did not show.
            named = user_input.get(CONF_PROBES, {})
            for number in self._shown_probes:
                probes[f"{CONF_PROBE_NAME_PREFIX}{number}"] = named.get(
                    f"{CONF_PROBE_NAME_PREFIX}{number}", ""
                )
            before = dict(current[CONF_CONTROLS])
            current[CONF_CONTROLS].update(user_input.get(CONF_CONTROLS, {}))
            # Read the choice back the way it will be used, so the two can't differ.
            self._settings = WeberOptions.from_mapping(current).as_dict()
            # Choosing less than grill controls also turns the burner override off.
            controls = self._settings[CONF_CONTROLS]
            newly_on = {
                "grill_warning": ControlAccess.GRILL
                == controls[CONF_CONTROL_ACCESS]
                != before[CONF_CONTROL_ACCESS],
                "burner_warning": controls[CONF_BURNER_OVERRIDE]
                and not before[CONF_BURNER_OVERRIDE],
            }
            self._warnings = [step for step, applies in newly_on.items() if applies]
            return self._show_warning_or_save()

        # Another probe can be reported while the form is open.
        self._shown_probes = numbers = known_probe_numbers(self.hass, self.config_entry)
        return self.async_show_form(
            step_id="init",
            description_placeholders=report_placeholders(
                support_report(stage="device_settings", entry=self.config_entry)
            ),
            data_schema=cast(
                Any,
                vol.Schema(
                    {
                        vol.Required(CONF_PROBES): section(
                            cast(
                                Any,
                                vol.Schema(
                                    {
                                        vol.Optional(
                                            f"{CONF_PROBE_NAME_PREFIX}{number}",
                                            description={
                                                "suggested_value": probes.get(
                                                    f"{CONF_PROBE_NAME_PREFIX}{number}", ""
                                                )
                                            },
                                        ): vol.All(str, vol.Length(max=40))
                                        for number in sorted(numbers)
                                    }
                                ),
                            ),
                            {"collapsed": False},
                        ),
                        vol.Required(CONF_CONTROLS): section(
                            cast(
                                Any,
                                vol.Schema(
                                    {
                                        vol.Required(
                                            CONF_CONTROL_ACCESS,
                                            default=current[CONF_CONTROLS][CONF_CONTROL_ACCESS],
                                        ): SelectSelector(
                                            SelectSelectorConfig(
                                                options=[level.value for level in ControlAccess],
                                                mode=SelectSelectorMode.LIST,
                                                translation_key="control_access",
                                            )
                                        ),
                                        vol.Required(
                                            CONF_BURNER_OVERRIDE,
                                            default=current[CONF_CONTROLS][CONF_BURNER_OVERRIDE],
                                        ): bool,
                                    }
                                ),
                            ),
                            {"collapsed": False},
                        ),
                    }
                ),
            ),
        )

    def _show_warning_or_save(self, errors: dict[str, str] | None = None) -> ConfigFlowResult:
        if not self._warnings:
            return self.async_create_entry(title="", data=self._settings)
        return self.async_show_form(
            step_id=self._warnings[0],
            data_schema=cast(
                Any, vol.Schema({vol.Required(CONF_WARNING_READ, default=False): bool})
            ),
            errors=errors,
        )

    async def async_step_grill_warning(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Turn on untested controls only after the warning is accepted."""

        if not (user_input or {}).get(CONF_WARNING_READ):
            return self._show_warning_or_save({"base": "warning_not_accepted"})
        self._warnings.pop(0)
        return self._show_warning_or_save()

    # The burner warning is accepted in the same way.
    async_step_burner_warning = async_step_grill_warning
