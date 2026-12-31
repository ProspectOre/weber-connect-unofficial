"""Transport coordinator and single-session lifecycle for Weber Connect."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from contextlib import suppress
from datetime import datetime, timezone
from typing import Any, Protocol

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HassJob, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .const import (
    CLOUD_OFFLINE_RETAINED_KEYS,
    CLOUD_READING_MAX_AGE,
    CONF_ANSWERS_REQUESTS,
    CONF_APPLIANCE_ID,
    CONF_CLOUD_PASSWORD,
    CONF_COMPANION_ID,
    CONF_MESSAGE_VERSION,
    CONF_TRANSPORT_FAMILY,
    DOMAIN,
    MAX_PROBE_SLOTS,
    PROBE_TARGET_FIELDS,
)
from .options import WeberOptions
from .state import normalize_state
from .support import SupportEvent, SupportJournal
from .timer_lengths import TimerLengths
from .weber_cloud import CloudConfig, WeberCloudClient
from .weber_cloud_socket import WeberCloudSession

_LOGGER = logging.getLogger(__name__)
OFFLINE_FAILURE_THRESHOLD = 3


class _TransportSession(Protocol):
    async def async_run(
        self,
        status_callback: Callable[[dict[str, Any]], None],
        error_callback: Callable[[str], None],
    ) -> None: ...

    def async_wake(self) -> None: ...

    async def async_close(self) -> None: ...


@callback
def _async_raise_credential_repair(
    hass: HomeAssistant, entry_id: str, placeholders: dict[str, str] | None
) -> None:
    """Ask for a hub to be paired again, without saving its name to disk.

    Home Assistant copies a persistent issue, with its name and data, into the
    diagnostics download. This one doesn't need to be: after a restart, the next
    rejected connection raises it again.
    """
    ir.async_create_issue(
        hass,
        DOMAIN,
        f"credentials_rejected_{entry_id}",
        data={"entry_id": entry_id},
        is_fixable=True,
        is_persistent=False,
        severity=ir.IssueSeverity.ERROR,
        translation_key="credentials_rejected",
        translation_placeholders=placeholders,
    )


class WeberCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Own one transport and publish its decoded appliance status."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.entry = entry
        self.options = WeberOptions.from_mapping(entry.options)
        if entry.data.get(CONF_TRANSPORT_FAMILY) == "portable":
            raise ConfigEntryError(
                "Direct portable probe telemetry requires verified authentication."
            )
        self.source = "cloud"
        self._transport_task: asyncio.Task[None] | None = None
        self._reading_expiry: Callable[[], None] | None = None
        self._last_cook_received_at: float | None = None
        self._reading_expiry_job = HassJob(
            self._async_expire_readings, "expire Weber telemetry", cancel_on_shutdown=True
        )
        self.support_journal = SupportJournal()
        self.last_error: str | None = None
        self.last_successful_update: str | None = None
        self.consecutive_failures = 0
        self.successful_updates = 0
        self.failed_updates = 0

        self._transport: _TransportSession
        appliance_id = str(entry.data[CONF_APPLIANCE_ID])
        config = CloudConfig.from_mapping(
            {
                "device_id": entry.data[CONF_COMPANION_ID],
                "device_password": entry.data[CONF_CLOUD_PASSWORD],
                "appliance_id": appliance_id,
            }
        )
        self.cloud_client = WeberCloudClient(config)
        self.cloud_session = WeberCloudSession(
            hass,
            self.cloud_client,
            appliance_id,
            message_version=entry.data.get(CONF_MESSAGE_VERSION),
            known_to_answer=entry.data.get(CONF_ANSWERS_REQUESTS) is True,
        )
        self.cloud_session.controls.access = self.options.control_access
        self.cloud_session.controls.burner_override = self.options.burner_override
        self.cloud_session.partial_callback = self._async_partial_status
        # Kept across restarts, when a hub may already have stopped taking requests.
        self.cloud_session.answer_callback = lambda answers: hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_ANSWERS_REQUESTS: answers}
        )
        # Entry options can change before Home Assistant finishes unloading.
        # Consult the current choice at each send, including during a reload.
        self.cloud_session.controls.options_provider = lambda: WeberOptions.from_mapping(
            entry.options
        )
        self._transport = self.cloud_session
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            always_update=False,
        )

        self.timer_lengths = TimerLengths(hass, entry)

    def initial_state(self) -> dict[str, Any]:
        """Return the complete idle entity shape before the transport starts."""

        return normalize_state(
            None,
            source=self.source,
            connected=False,
            last_successful_update=self.last_successful_update,
        )

    def async_start(self) -> None:
        """Start the one entry-owned transport task."""

        if self._transport_task is not None:
            return
        # Versions before 3.0.1 raised a repair after routine cloud outages.
        # A powered-off hub is normal. Clear every retired issue at startup,
        # including one orphaned when an earlier config entry was removed.
        registry = ir.async_get(self.hass)
        ours = [issue for (domain, _), issue in registry.issues.items() if domain == DOMAIN]
        for issue in ours:
            issue_id = issue.issue_id
            if issue_id.startswith("connection_lost_"):
                ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            elif issue_id.startswith("credentials_rejected_") and issue.is_persistent:
                # Versions through 3.4.0b11 saved this one to disk. Replace it for
                # every hub, because one hub's diagnostics list them all.
                _async_raise_credential_repair(
                    self.hass,
                    issue_id.removeprefix("credentials_rejected_"),
                    issue.translation_placeholders,
                )
        self._transport_task = self.entry.async_create_background_task(
            self.hass,
            self._transport.async_run(self._async_status, self._async_error),
            name=f"{DOMAIN} {self.source} session",
        )

    @callback
    def _async_status(self, status: dict[str, Any]) -> None:
        """Publish a decoded transport status into Home Assistant."""

        now = self.hass.loop.time()
        received_at = getattr(self.cloud_session, "cook_received_at", None)
        if received_at is None:
            received_at = now
        age = max(0.0, now - received_at)
        if age > 0 and age >= CLOUD_READING_MAX_AGE:
            return
        new_tick = received_at != self._last_cook_received_at
        self._last_cook_received_at = received_at
        if new_tick:
            self.successful_updates += 1
        if self.successful_updates == 1 or self.consecutive_failures:
            self.support_journal.record(SupportEvent.CONNECTED)
        self.last_error = None
        if new_tick:
            self.last_successful_update = datetime.now(timezone.utc).isoformat()
        self.consecutive_failures = 0
        if new_tick or self._reading_expiry is None:
            self._async_cancel_reading_expiry()
            self._reading_expiry = async_call_later(
                self.hass, CLOUD_READING_MAX_AGE - age, self._reading_expiry_job
            )
        ir.async_delete_issue(
            self.hass,
            DOMAIN,
            f"credentials_rejected_{self.entry.entry_id}",
        )
        normalized = normalize_state(
            status,
            source=self.source,
            connected=True,
            last_successful_update=self.last_successful_update,
        )
        if normalized["last_reported_cloud_connection_status"] is None:
            normalized["last_reported_cloud_connection_status"] = (self.data or {}).get(
                "last_reported_cloud_connection_status"
            )
        self.async_set_updated_data(normalized)
        self._async_update_device_versions(normalized)

    @callback
    def _async_update_device_versions(self, normalized: dict[str, Any]) -> None:
        """Keep the device registry aligned with reported firmware and hardware."""
        identity = self.entry.unique_id or self.entry.entry_id
        device_registry = dr.async_get(self.hass)
        device = next(
            (
                registered
                for registered in dr.async_entries_for_config_entry(
                    device_registry, self.entry.entry_id
                )
                if (DOMAIN, identity) in registered.identifiers
            ),
            None,
        )
        software_version = normalized.get("software_version")
        hardware_version = normalized.get("hardware_version")
        if device is not None and software_version is not None and hardware_version is not None:
            device_registry.async_update_device(
                device.id,
                sw_version=software_version,
                hw_version=hardware_version,
            )
        elif device is not None and software_version is not None:
            device_registry.async_update_device(device.id, sw_version=software_version)
        elif device is not None and hardware_version is not None:
            device_registry.async_update_device(device.id, hw_version=hardware_version)

    @callback
    def _async_partial_status(self, status: dict[str, Any]) -> None:
        """Publish fields from the current cook without renewing its freshness."""
        if (
            self.consecutive_failures
            or self._reading_expiry is None
            or self._last_cook_received_at is None
            or self.hass.loop.time() - self._last_cook_received_at >= CLOUD_READING_MAX_AGE
        ):
            return
        normalized = normalize_state(
            status,
            source=self.source,
            connected=True,
            last_successful_update=self.last_successful_update,
        )
        previous = self.data or {}
        normalized["updated_at"] = previous.get("updated_at")
        if normalized["last_reported_cloud_connection_status"] is None:
            normalized["last_reported_cloud_connection_status"] = previous.get(
                "last_reported_cloud_connection_status"
            )
        self.async_set_updated_data(normalized)
        self._async_update_device_versions(normalized)

    @callback
    def _async_error(self, message: str) -> None:
        """Record a bounded transport failure without hiding temperature entities."""

        self.support_journal.record(SupportEvent.DISCONNECTED, message)
        self.last_error = message
        self.failed_updates += 1
        self.consecutive_failures += 1
        if self.consecutive_failures >= OFFLINE_FAILURE_THRESHOLD:
            self._async_expire_readings()
        elif self.last_successful_update is None or self._reading_expiry is not None:
            pending = dict(self.data or self.initial_state())
            reading_status = "reconnecting" if self.last_successful_update else "waiting"
            pending["reading_status"] = reading_status
            pending["cloud_connection_status"] = None
            for number in range(1, MAX_PROBE_SLOTS + 1):
                pending[f"probe_{number}_reading_status"] = reading_status
                for target_key in PROBE_TARGET_FIELDS:
                    pending[f"probe_{number}_{target_key}"] = None
            self.async_set_updated_data(pending)
        if self.source == "cloud" and self.cloud_session is not None:
            if self.cloud_session.error_kind == "credentials":
                _async_raise_credential_repair(
                    self.hass, self.entry.entry_id, {"name": self.entry.title}
                )
                return

    @callback
    def _async_cancel_reading_expiry(self) -> None:
        if self._reading_expiry is not None:
            self._reading_expiry()
            self._reading_expiry = None

    @callback
    def _async_expire_readings(self, _now: datetime | None = None) -> None:
        """Clear stale telemetry even when a network operation is still pending."""
        self._async_cancel_reading_expiry()
        offline_state = normalize_state(
            None,
            source=self.source,
            connected=False,
            last_successful_update=self.last_successful_update,
        )
        if self.source == "cloud":
            previous_state = self.data or {}
            offline_state.update(
                {key: previous_state.get(key) for key in CLOUD_OFFLINE_RETAINED_KEYS}
            )
        self.async_set_updated_data(offline_state)

    async def async_close(self) -> None:
        """Cancel all entry work and release the selected transport."""

        self.cloud_session.controls.revoke()
        if self._transport_task is not None:
            self._transport_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._transport_task
        self._transport_task = None
        self._async_cancel_reading_expiry()
        await self._transport.async_close()
        await self.async_shutdown()
        await self.hass.async_add_executor_job(self.cloud_client.close)
