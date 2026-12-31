"""What Home Assistant's own diagnostics download contains, using made-up data.

Home Assistant adds its Repairs to the file after the integration returns its part,
so these tests request the file the way the browser does.
"""

from __future__ import annotations

import asyncio
import dataclasses
from collections.abc import AsyncIterator
from http import HTTPStatus
from unittest.mock import patch

import pytest
import pytest_asyncio
from homeassistant.components.diagnostics import DiagnosticsPlatformData
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component

from custom_components.weber_connect.const import (
    CONF_APPLIANCE_ID,
    CONF_CLOUD_PASSWORD,
    CONF_COMPANION_ID,
    DOMAIN,
)
from custom_components.weber_connect.weber_cloud_socket import (
    WeberCloudCredentialError,
    WeberCloudSession,
)
from tests_native.ha_testing import MockConfigEntry

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")

ADDRESS = "AA:BB:CC:DD:EE:01"
OTHER_ADDRESS = "AA:BB:CC:DD:EE:02"
TITLE = "Example family patio hub"
OTHER_TITLE = "Example cabin hub"
PASSWORD = "made-up-password"
COMPANION_ID = "11" * 16
APPLIANCE_ID = "22" * 16
PRIVATE = (TITLE, OTHER_TITLE, ADDRESS, OTHER_ADDRESS, PASSWORD, COMPANION_ID, APPLIANCE_ID)

# Home Assistant 2027.1 is the first to redact Repairs for an integration.
REDACTS_REPAIRS = "issue_keys_to_redact" in {
    field.name for field in dataclasses.fields(DiagnosticsPlatformData)
}


def _hub(hass, title: str, address: str) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=title,
        unique_id=address,
        data={
            "address": address,
            CONF_COMPANION_ID: COMPANION_ID,
            CONF_CLOUD_PASSWORD: PASSWORD,
            CONF_APPLIANCE_ID: APPLIANCE_ID,
        },
    )
    entry.add_to_hass(hass)
    return entry


def _issue_id(entry: MockConfigEntry) -> str:
    return f"credentials_rejected_{entry.entry_id}"


async def _wait_for_repair(hass, entry: MockConfigEntry) -> ir.IssueEntry:
    async def wait() -> ir.IssueEntry:
        while True:
            issue = ir.async_get(hass).async_get_issue(DOMAIN, _issue_id(entry))
            if issue is not None and issue.active and issue.data is not None:
                return issue
            await asyncio.sleep(0.01)

    return await asyncio.wait_for(wait(), timeout=5)


@pytest_asyncio.fixture(name="rejected")
async def rejected_hub(hass) -> AsyncIterator[MockConfigEntry]:
    """Two hubs whose saved credentials the simulated cloud refuses."""
    assert await async_setup_component(hass, "diagnostics", {})
    entry = _hub(hass, TITLE, ADDRESS)
    other = _hub(hass, OTHER_TITLE, OTHER_ADDRESS)
    with patch.object(
        WeberCloudSession,
        "_async_use_socket",
        side_effect=WeberCloudCredentialError("Rejected in this test"),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        await _wait_for_repair(hass, entry)
        await _wait_for_repair(hass, other)
        yield entry
        for hub in (entry, other):
            assert await hass.config_entries.async_unload(hub.entry_id)
        await hass.async_block_till_done()


async def _download(client, entry: MockConfigEntry) -> tuple[str, dict]:
    response = await client.get(f"/api/diagnostics/config_entry/{entry.entry_id}")
    assert response.status == HTTPStatus.OK
    return await response.text(), await response.json()


async def test_export_with_a_rejected_hub_names_no_hub(hass, hass_client, rejected) -> None:
    body, export = await _download(await hass_client(), rejected)

    for private in PRIVATE:
        assert private not in body
    issues = {issue["issue_id"]: issue for issue in export["issues"]}
    assert _issue_id(rejected) in issues
    for issue in issues.values():
        assert not issue.get("data")
        assert not issue.get("translation_placeholders")
    assert export["data"]["last_error"] == "credentials_rejected"
    assert export["data"]["entry"][CONF_CLOUD_PASSWORD] == "**REDACTED**"

    # The random entry ID remains only where Home Assistant itself puts it.
    for issue in issues.values():
        issue.pop("issue_id")
        issue.pop("config_entry_id", None)
    assert rejected.entry_id not in str(export)


async def test_download_leaves_the_repair_usable(hass, hass_client, rejected) -> None:
    """The person still sees which hub to pair again, and the Repair still opens that."""
    assert await async_setup_component(hass, "repairs", {})
    client = await hass_client()
    await _download(client, rejected)

    issue = ir.async_get(hass).async_get_issue(DOMAIN, _issue_id(rejected))
    assert issue is not None
    assert issue.translation_placeholders == {"name": TITLE}
    response = await client.post(
        "/api/repairs/issues/fix", json={"handler": DOMAIN, "issue_id": issue.issue_id}
    )
    assert response.status == HTTPStatus.OK
    assert (await response.json())["type"] == "create_entry"
    await hass.async_block_till_done()
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue.issue_id) is None
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [flow["context"]["entry_id"] for flow in flows] == [rejected.entry_id]
    assert flows[0]["context"]["source"] == SOURCE_REAUTH


def _save_like_an_older_version(hass, entry_id: str, title: str) -> None:
    """Versions through 3.4.0b11 saved the hub's name to disk with the Repair."""
    ir.async_create_issue(
        hass,
        DOMAIN,
        f"credentials_rejected_{entry_id}",
        data={"entry_id": entry_id},
        is_fixable=True,
        is_persistent=True,
        severity=ir.IssueSeverity.ERROR,
        translation_key="credentials_rejected",
        translation_placeholders={"name": title},
    )


async def test_saved_repairs_lose_their_names_before_any_hub_loads(hass, hass_client) -> None:
    """No hub has to start, and a hub since removed is covered too."""
    assert await async_setup_component(hass, "diagnostics", {})
    entry = _hub(hass, TITLE, ADDRESS)
    _save_like_an_older_version(hass, entry.entry_id, TITLE)
    _save_like_an_older_version(hass, "removed-hub", OTHER_TITLE)

    with patch("custom_components.weber_connect.async_setup_entry", return_value=False):
        assert await async_setup_component(hass, DOMAIN, {})
        await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR
    body, export = await _download(await hass_client(), entry)

    assert TITLE not in body
    assert OTHER_TITLE not in body
    assert len(export["issues"]) == 2
    # The Repair is still there for the person, with the name.
    issue = ir.async_get(hass).async_get_issue(DOMAIN, _issue_id(entry))
    assert issue is not None
    assert issue.active
    assert issue.data == {"entry_id": entry.entry_id}
    assert issue.translation_placeholders == {"name": TITLE}


async def test_no_file_before_the_integration_sets_up(hass, hass_client) -> None:
    """With every hub disabled there is no clean-up, but no download either."""
    assert await async_setup_component(hass, "diagnostics", {})
    entry = _hub(hass, TITLE, ADDRESS)
    _save_like_an_older_version(hass, entry.entry_id, TITLE)

    response = await (await hass_client()).get(f"/api/diagnostics/config_entry/{entry.entry_id}")

    assert response.status == HTTPStatus.NOT_FOUND


@pytest.mark.skipif(not REDACTS_REPAIRS, reason="Home Assistant 2027.1 added this")
async def test_home_assistant_redacts_any_repair_that_is_saved(hass, hass_client) -> None:
    assert await async_setup_component(hass, "diagnostics", {})
    assert await async_setup_component(hass, DOMAIN, {})
    entry = _hub(hass, TITLE, ADDRESS)
    _save_like_an_older_version(hass, entry.entry_id, TITLE)

    body, export = await _download(await hass_client(), entry)

    assert TITLE not in body
    assert export["issues"][0]["data"] == {"entry_id": "**REDACTED**"}
    assert export["issues"][0]["translation_placeholders"] == {"name": "**REDACTED**"}


async def test_export_before_the_hub_loads(hass, hass_client) -> None:
    """A hub that never started still gives a file, with nothing private in it."""
    assert await async_setup_component(hass, "diagnostics", {})
    assert await async_setup_component(hass, DOMAIN, {})
    entry = _hub(hass, TITLE, ADDRESS)

    body, export = await _download(await hass_client(), entry)

    for private in PRIVATE:
        assert private not in body
    assert set(export["data"]) >= {"support_report", "last_pairing_service_lists"}
    assert "entry" not in export["data"]


async def test_device_has_no_separate_export(hass, hass_client, rejected) -> None:
    """The hub is the config entry, so its page offers the config entry's file."""
    device = dr.async_entries_for_config_entry(dr.async_get(hass), rejected.entry_id)[0]
    client = await hass_client()
    response = await client.get(
        f"/api/diagnostics/config_entry/{rejected.entry_id}/device/{device.id}"
    )
    assert response.status == HTTPStatus.NOT_FOUND
