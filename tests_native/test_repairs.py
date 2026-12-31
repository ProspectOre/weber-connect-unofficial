"""Native Home Assistant credential-repair coverage."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir

from custom_components.weber_connect.const import DOMAIN
from custom_components.weber_connect.issues import async_clean_up_saved_issues
from custom_components.weber_connect.repairs import async_create_fix_flow
from tests_native.ha_testing import MockConfigEntry

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")


@pytest.mark.asyncio
async def test_repair_rejects_retired_connection_issue_and_invalid_data(hass: object) -> None:
    with pytest.raises(ValueError, match="no longer supported"):
        await async_create_fix_flow(
            hass,
            "connection_lost_retired",
            {"entry_id": "retired"},
        )
    with pytest.raises(ValueError, match="missing its config entry"):
        await async_create_fix_flow(hass, "credentials_rejected_invalid", None)


@pytest.mark.asyncio
async def test_credential_repair_starts_reauth_without_removing_entry(hass: object) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data={}, unique_id="rejected-hub")
    entry.add_to_hass(hass)
    flow = await async_create_fix_flow(
        hass,
        f"credentials_rejected_{entry.entry_id}",
        {"entry_id": entry.entry_id},
    )
    flow.hass = hass

    result = await flow.async_step_init()
    assert result["type"] is FlowResultType.FORM

    with patch.object(type(entry), "async_start_reauth") as start:
        result = await flow.async_step_confirm({})
    start.assert_called_once_with(hass)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert hass.config_entries.async_get_entry(entry.entry_id) is entry


@pytest.mark.asyncio
async def test_credential_repair_finishes_if_entry_was_removed(hass: object) -> None:
    """A repair opened before entry deletion must not start a replacement flow."""
    flow = await async_create_fix_flow(
        hass, "credentials_rejected_removed", {"entry_id": "removed"}
    )
    flow.hass = hass
    with patch.object(hass.config_entries.flow, "async_init") as start:
        result = await flow.async_step_confirm({})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    start.assert_not_called()


async def test_setup_clears_retired_repairs_and_keeps_current_ones(hass) -> None:
    for issue_id in (
        "connection_lost_a",
        "connection_lost_removed-entry",
        "credentials_rejected_a",
    ):
        ir.async_create_issue(
            hass,
            "weber_connect",
            issue_id,
            is_fixable=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key=issue_id.rpartition("_")[0],
        )

    async_clean_up_saved_issues(hass)

    left = [issue_id for domain, issue_id in ir.async_get(hass).issues if domain == "weber_connect"]
    assert left == ["credentials_rejected_a"]
