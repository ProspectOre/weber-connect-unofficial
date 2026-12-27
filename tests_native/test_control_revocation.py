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
            StartProbeTarget(0, 1, target_dc=600),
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


async def test_disconnect_preserves_registered_controls_and_probe_limits(hass):
    from homeassistant.helpers import entity_registry as er

    from custom_components.weber_connect.const import DOMAIN
    from tests_native.test_cook_commands import limit
    from tests_native.test_cook_controls import ADDRESS

    entry = controlled_entry(hass, ControlAccess.GRILL, override=True)
    hub = simulated_grill()
    hub.capabilities += limit(200, 700)
    with connected_to(hub):
        await set_up(hass, entry)
        registry = er.async_get(hass)
        controls = entry.runtime_data.coordinator.cloud_session.controls

        def registered():
            return {
                item.entity_id
                for item in er.async_entries_for_config_entry(registry, entry.entry_id)
            }

        before = registered()
        optional = [
            registry.async_get_entity_id(platform, DOMAIN, f"{ADDRESS}_{key}")
            for platform, key in [
                ("number", "burner_1_set_level"),
                ("button", "confirm_burner"),
                ("button", "toggle_light"),
                ("switch", "prepare_shutdown"),
                ("button", "confirm_shutdown"),
                ("number", "set_grill_target"),
                ("button", "confirm_grill_target"),
            ]
        ]
        timer = registry.async_get_entity_id("button", DOMAIN, f"{ADDRESS}_timer_1_start")
        assert all(hass.states.get(entity).state != "unavailable" for entity in [*optional, timer])
        assert before and controls.reported.shutdown and controls.burners_supported
        controls.connection_closed()
        entry.runtime_data.coordinator.async_update_listeners()
        assert registered() == before
        assert all(hass.states.get(entity).state == "unavailable" for entity in optional)
        assert hass.states.get(timer).state != "unavailable"
        assert controls.limits(0).maximum_dc == 700
        assert not controls.reported.shutdown and not controls.burners_supported
        assert await hass.config_entries.async_unload(entry.entry_id)


async def test_unusable_probe_range_disables_the_number_and_keeps_existing_target(hass):
    from homeassistant.helpers import entity_registry as er

    from custom_components.weber_connect.const import DOMAIN
    from tests_native.test_cook_commands import limit
    from tests_native.test_cook_controls import ACTIVE, ADDRESS

    entry = controlled_entry(hass, ControlAccess.GRILL)
    hub = simulated_grill()
    hub.capabilities += limit(3100, 3200)
    hub.probes[0].update(state=ACTIVE, plan=1, temperature=250)
    with connected_to(hub):
        await set_up(hass, entry)
        registry = er.async_get(hass)
        entity_id = registry.async_get_entity_id("number", DOMAIN, f"{ADDRESS}_probe_1_set_target")
        assert hass.states.get(entity_id).state == "unavailable"
        with pytest.raises(CookControlError, match="probe_limits_unavailable"):
            await entry.runtime_data.coordinator.cloud_session.controls.async_set_probe_target(
                0, 60
            )
        assert not hub.commands
        assert await hass.config_entries.async_unload(entry.entry_id)
