"""Changing a control choice revokes permission even while unload is pending."""

import asyncio
from unittest.mock import patch

import pytest

from custom_components.weber_connect.cook_commands import (
    BurnerSetting,
    RemoveProbeTarget,
    ResetTimer,
    SendProbeTarget,
    SetBurners,
    SetDisplayContent,
    SetDisplayName,
    SetGrillTemperature,
    SetTemperatureUnit,
    ShutDown,
    StartProbeTarget,
    StartTimer,
    ToggleLight,
)
from custom_components.weber_connect.cook_controls import CommandNotSentError, CookControlError
from custom_components.weber_connect.options import ControlAccess, WeberOptions
from tests_native.test_cook_controls import (
    connected_to,
    controlled_entry,
    set_up,
    simulated_grill,
)

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")


async def test_saved_choice_applies_before_unload_starts(hass):
    entry = controlled_entry(hass, ControlAccess.GRILL, override=True)
    hub = simulated_grill()
    with connected_to(hub):
        await set_up(hass, entry)
        controls = entry.runtime_data.coordinator.cloud_session.controls
        assert controls.permits(ToggleLight())
        hass.config_entries.async_update_entry(
            entry, options=WeberOptions(control_access=ControlAccess.CONTROLS).as_dict()
        )
        assert not controls.permits(ToggleLight())
        assert not controls.burners_supported
        assert await hass.config_entries.async_unload(entry.entry_id)


async def test_saved_read_only_rejects_every_command_at_the_write(hass):
    entry = controlled_entry(hass, ControlAccess.GRILL, override=True)
    hub = simulated_grill()
    with connected_to(hub):
        await set_up(hass, entry)
        session = entry.runtime_data.coordinator.cloud_session
        hass.config_entries.async_update_entry(entry, options={})
        for command in (
            StartTimer(0, 5),
            ResetTimer(0),
            SendProbeTarget(0, 1, 600),
            StartProbeTarget(0, 1),
            RemoveProbeTarget(0, 1),
            SetDisplayName("Hub"),
            SetTemperatureUnit(False),
            SetDisplayContent(1),
            ToggleLight(),
            SetGrillTemperature(1500),
            SetBurners((BurnerSetting(0, True, 141, False),), chosen_index=0, chosen_level=6),
            ShutDown(),
        ):
            with pytest.raises(CommandNotSentError):
                await session.async_send_cook_command(command)
        assert hub.commands == []
        assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize("unload_succeeds", [True, False])
async def test_read_only_revokes_a_running_change(hass, unload_succeeds):
    entry = controlled_entry(hass, ControlAccess.GRILL)
    hub = simulated_grill()
    with connected_to(hub):
        await set_up(hass, entry)
        controls = entry.runtime_data.coordinator.cloud_session.controls
        hub.ignored = {5}
        controls.prepare_grill_temperature(150)
        change = asyncio.create_task(controls.async_confirm_grill_temperature())
        await asyncio.sleep(0.1)
        hass.config_entries.async_update_entry(
            entry, options=WeberOptions(control_access=ControlAccess.READ_ONLY).as_dict()
        )
        original = hass.config_entries.async_unload_platforms

        async def unload(*args):
            hub.ignored.clear()
            hub.report()
            await asyncio.sleep(0.2)
            return await original(*args) if unload_succeeds else False

        from custom_components.weber_connect import async_unload_entry

        with patch.object(hass.config_entries, "async_unload_platforms", unload):
            await async_unload_entry(hass, entry)
        try:
            await change
        except CookControlError:
            pass
        assert hub.commands == []
        if not unload_succeeds:
            hass.config_entries.async_update_entry(
                entry, options=WeberOptions(control_access=ControlAccess.GRILL).as_dict()
            )
            assert not controls.permits(ToggleLight())
            await entry.runtime_data.coordinator.async_close()
