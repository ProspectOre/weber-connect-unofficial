"""The Repairs this integration raises, and those earlier versions left behind."""

from __future__ import annotations

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir

from .const import DOMAIN

_CREDENTIALS_REJECTED = "credentials_rejected_"


@callback
def async_raise_credential_repair(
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
        f"{_CREDENTIALS_REJECTED}{entry_id}",
        data={"entry_id": entry_id},
        is_fixable=True,
        is_persistent=False,
        severity=ir.IssueSeverity.ERROR,
        translation_key="credentials_rejected",
        translation_placeholders=placeholders,
    )


@callback
def async_clear_credential_repair(hass: HomeAssistant, entry_id: str) -> None:
    """Remove the Repair once Weber accepts the hub again."""
    ir.async_delete_issue(hass, DOMAIN, f"{_CREDENTIALS_REJECTED}{entry_id}")


@callback
def async_clean_up_saved_issues(hass: HomeAssistant) -> None:
    """Clear what earlier versions saved, including for hubs since removed.

    This runs in the integration's setup. Home Assistant offers no diagnostics for
    an integration before that, so a saved name can't reach the file.
    """
    registry = ir.async_get(hass)
    ours = [issue for (domain, _), issue in registry.issues.items() if domain == DOMAIN]
    for issue in ours:
        issue_id = issue.issue_id
        if issue_id.startswith("connection_lost_"):
            # Versions before 3.0.1 raised this after routine cloud outages, but a
            # powered-off hub is normal.
            ir.async_delete_issue(hass, DOMAIN, issue_id)
        elif issue_id.startswith(_CREDENTIALS_REJECTED) and issue.is_persistent:
            # Versions through 3.4.0b11 saved this one to disk.
            async_raise_credential_repair(
                hass,
                issue_id.removeprefix(_CREDENTIALS_REJECTED),
                issue.translation_placeholders,
            )
