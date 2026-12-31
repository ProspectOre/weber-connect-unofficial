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
from homeassistant.config_entries import SOURCE_REAUTH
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


async def test_repair_saved_by_an_older_version_is_replaced(hass, hass_client) -> None:
    """Versions through 3.4.0b11 saved the hub's name to disk with the Repair."""
    assert await async_setup_component(hass, "diagnostics", {})
    entry = _hub(hass, TITLE, ADDRESS)
    ir.async_create_issue(
        hass,
        DOMAIN,
        _issue_id(entry),
        data={"entry_id": entry.entry_id},
        is_fixable=True,
        is_persistent=True,
        severity=ir.IssueSeverity.ERROR,
        translation_key="credentials_rejected",
        translation_placeholders={"name": TITLE},
    )
    release = asyncio.Event()

    async def reject(*_args: object) -> None:
        await release.wait()
        raise WeberCloudCredentialError("Rejected in this test")

    with patch.object(WeberCloudSession, "_async_use_socket", side_effect=reject):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        client = await hass_client()
        if REDACTS_REPAIRS:
            body, export = await _download(client, entry)
            assert TITLE not in body
            assert export["issues"][0]["data"] == {"entry_id": "**REDACTED**"}
            assert export["issues"][0]["translation_placeholders"] == {"name": "**REDACTED**"}

        release.set()
        async with asyncio.timeout(5):
            while ir.async_get(hass).issues[(DOMAIN, _issue_id(entry))].is_persistent:
                await asyncio.sleep(0.01)
        body, _export = await _download(client, entry)
        assert TITLE not in body
        assert await hass.config_entries.async_unload(entry.entry_id)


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
