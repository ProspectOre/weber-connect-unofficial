"""Product contracts for the clean-slate 3.0 native integration."""

from __future__ import annotations

import json
import tomllib
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from custom_components.weber_connect.binary_sensor import (
    WeberChargingBinarySensor,
    WeberConnectionBinarySensor,
    WeberCookingBinarySensor,
)
from custom_components.weber_connect.binary_sensor import (
    async_setup_entry as async_setup_binary_sensor_entry,
)
from custom_components.weber_connect.bluetooth import generate_identity
from custom_components.weber_connect.const import (
    CONF_CONNECTION,
    CONF_CONNECTION_MODE,
    CONF_CONTROLS,
    CONF_PROBE_NAME_PREFIX,
    CONF_PROBES,
    DOMAIN,
    NAME,
)
from custom_components.weber_connect.entity import WeberEntity, build_entity_unique_id
from custom_components.weber_connect.options import ConnectionMode, WeberOptions
from custom_components.weber_connect.saber_frames import parse_cook_session_status_payload
from custom_components.weber_connect.sensor import COOK_MODE_OPTIONS, SENSORS, WeberSensor
from custom_components.weber_connect.sensor import (
    async_setup_entry as async_setup_sensor_entry,
)
from custom_components.weber_connect.state import normalize_state
from custom_components.weber_connect.transport_family import classify_discovery

ROOT = Path(__file__).resolve().parents[1]


def test_manifest_and_hacs_contract() -> None:
    manifest = json.loads((ROOT / "custom_components" / DOMAIN / "manifest.json").read_text())
    hacs = json.loads((ROOT / "hacs.json").read_text())
    assert manifest["domain"] == DOMAIN
    assert (
        manifest["version"]
        == tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    )
    assert manifest["config_flow"] is True
    assert manifest["dependencies"] == ["bluetooth_adapters"]
    assert manifest["iot_class"] == "cloud_polling"
    # Bluetooth pairs the hub; readings and controls use Weber Cloud.
    assert manifest["connectivity"] == ["bluetooth", "cloud"]
    assert {row.get("manufacturer_id") for row in manifest["bluetooth"]} >= {
        0x0DF2,
        0x07C5,
    }
    assert hacs["homeassistant"] == "2026.7.0"
    assert manifest["name"] == NAME == "Weber Connect Unofficial"
    assert hacs["name"] == NAME
    assert manifest["documentation"].endswith("/weber-connect-unofficial")
    assert manifest["issue_tracker"].endswith("/weber-connect-unofficial/issues")


def test_source_strings_match_english_translations() -> None:
    integration = ROOT / "custom_components" / DOMAIN
    strings = json.loads((integration / "strings.json").read_text())
    translations = json.loads((integration / "translations" / "en.json").read_text())
    assert strings == translations
    no_devices = strings["config"]["step"]["no_devices"]["description"]
    for required_guidance in (
        "Initial setup requires a connectable Bluetooth path",
        "Weber Cloud",
        "Fully close the Weber app",
        "turn off Bluetooth",
        "active ESPHome Bluetooth proxy with a free connection slot",
    ):
        assert required_guidance in no_devices


def test_ep_thermometer_power_approval_is_scoped_to_three_dash_display() -> None:
    integration = ROOT / "custom_components" / DOMAIN
    strings = json.loads((integration / "strings.json").read_text())
    approval = strings["config"]["progress"]["approve_hub"]
    assert (
        "**EP-series WiFi Thermometer:** if its display shows three dashes, "
        "press its power button once."
    ) in approval
    assert "**Other grill controllers:** use the dial or confirmation control" in approval
    assert approval.count("press its power button once") == 1


def test_entity_identity_depends_only_on_hub_and_physical_slot() -> None:
    unique_id = build_entity_unique_id("AA:BB:CC:DD:EE:FF", "probe_2_temperature")
    assert unique_id == "AA:BB:CC:DD:EE:FF_probe_2_temperature"


@pytest.mark.parametrize(
    ("model_id", "title", "expected"),
    [
        (2, "Device ABCD", "SmokeFire"),
        (1, "SEARWOOD 600 1234", "Searwood 600"),
        (None, "Searwood XL 600", "Searwood XL 600"),
        (None, "SEARWOOD 6000", "Weber Connect controller"),
        (8, "Searwood 600", "Genesis Smart Grill"),
        (1, "Connect Hub ABCD", "Connect Smart Grilling Hub"),
        (1, "SmokeFire ABCD", "SmokeFire"),
        (7, "SmokeFire 0638", "Spirit Smart Grill"),
        (8, "Device ABCD", "Genesis Smart Grill"),
        (None, "SmokeFire 0638", "SmokeFire"),
        (None, "SiLabs 0638", "Weber Connect controller"),
    ],
)
def test_device_model_uses_observed_product_evidence(
    model_id: int | None, title: str, expected: str
) -> None:
    coordinator = SimpleNamespace(
        data={}, last_update_success=True, async_add_listener=MagicMock(return_value=MagicMock())
    )
    entry = SimpleNamespace(
        unique_id="hub",
        entry_id="entry",
        title=title,
        data={"address": "AA:BB:CC:DD:EE:FF", "model_id": model_id},
    )
    entity = WeberEntity(coordinator, entry, "grill_temperature")  # type: ignore[arg-type]
    assert entity._attr_device_info["model"] == expected


def test_private_identity_has_official_companion_shape() -> None:
    identity = generate_identity()
    assert len(identity.companion_id) == 32
    assert len(identity.public_key) == 128
    int(identity.companion_id + identity.public_key, 16)


def test_weber_discovery_matches_company_ids_and_names() -> None:
    assert classify_discovery(SimpleNamespace(manufacturer_data={0x0DF2: b"x"}, name="Hub"))
    assert classify_discovery(SimpleNamespace(manufacturer_data={}, name="Weber Connect"))
    assert not classify_discovery(SimpleNamespace(manufacturer_data={1: b"x"}, name="Speaker"))


def test_normalized_state_contains_grill_temperature_and_probe_slots() -> None:
    state = normalize_state(
        {
            "actual_cavity_temp_c": 121.5,
            "battery_level": 64,
            "is_charging": True,
            "probes": [
                "invalid",
                {"probe_number": True, "probe_temp_c": 99.0},
                {"probe_number": 17, "probe_temp_c": 99.0},
                {
                    "probe_number": 4,
                    "probe_temp_c": None,
                    "state": "Not connected",
                },
                {
                    "probe_number": 2,
                    "probe_temp_c": 25.4,
                    "battery_level": 87,
                    "state": "CONNECTED",
                    "probe_type": "MEAT",
                },
            ],
            "active_cook": {
                "title": "Private recipe",
                "current_instruction": "Private instruction",
            },
        },
        source="cloud",
        connected=True,
    )
    assert state["probe_1_temperature"] is None
    assert state["probe_2_temperature"] == 25.4
    assert state["probe_2_battery"] == 87
    assert state["reported_probe_numbers"] == (2, 4)
    assert state["grill_temperature"] == 121.5
    assert state["battery_level"] == 64
    assert state["is_charging"] is True
    assert state["source"] == "cloud"
    assert state["connected"] is True
    assert "status" not in state
    assert "active_recipe" not in state
    assert "current_instruction" not in state
    assert "cavity_1_temperature" not in state
    assert "timer_1_remaining" not in state


def test_normalized_state_bounds_reported_probe_slots_to_sixteen() -> None:
    state = normalize_state(
        {
            "probes": [
                {"probe_number": n, "probe_temp_c": float(n)} for n in (5, 6, 16, 17, 0, True)
            ]
        },
        source="bluetooth",
        connected=True,
    )
    assert state["reported_probe_numbers"] == (5, 6, 16)
    assert state["probe_6_temperature"] == 6.0
    assert state["probe_16_temperature"] == 16.0
    assert "probe_17_temperature" not in state


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({}, 176.7),
        ({"temperature_unit": "celsius"}, 177.0),
        ({"temperature_unit": None}, 176.8),
        ({"fahrenheit_display_cavity_temp_c": None}, 176.8),
        ({"fahrenheit_display_cavity_temp_c": None, "display_cavity_temp_c": None}, 181.5),
    ],
)
def test_grill_temperature_is_the_one_the_device_displays(changes, expected) -> None:
    raw = {
        "temperature_unit": "fahrenheit",
        "fahrenheit_display_cavity_temp_c": 176.7,
        "celsius_display_cavity_temp_c": 177.0,
        "display_cavity_temp_c": 176.8,
        "actual_cavity_temp_c": 181.5,
    }
    state = normalize_state({**raw, **changes}, source="cloud", connected=True)
    assert state["grill_temperature"] == expected


@pytest.mark.parametrize(
    ("mode", "target"),
    [(b"\x03\x01\x01", 135.0), (b"", 135.0), (b"\x03\x01\xc8", 135.0), (b"\x03\x01\x00", None)],
)
def test_a_grill_that_is_not_cooking_has_no_target(mode, target) -> None:
    raw = parse_cook_session_status_payload(b"\x01\x02" + (1350).to_bytes(2, "little") + mode)
    state = normalize_state(raw, source="cloud", connected=True)
    assert state["target_grill_temperature"] == target


@pytest.mark.parametrize(("mode", "cooking"), [("pizza", True), ("clean", False)])
def test_pizza_is_a_cook_and_cleaning_is_not(mode, cooking) -> None:
    raw = {"device_state": "active", "cook_mode": mode}
    assert normalize_state(raw, source="cloud", connected=True)["cooking"] is cooking
    assert mode in COOK_MODE_OPTIONS


@pytest.mark.parametrize(
    ("device_state", "cook_mode", "expected"),
    [
        ("active", "grill", True),
        ("active", "smoke_boost", True),
        ("active", "clean", False),
        ("active", "unknown", False),
        ("idle", "grill", False),
        ("shutting_down", "grill", False),
    ],
)
def test_a_pellet_grill_holding_a_cook_mode_is_cooking(
    device_state: str, cook_mode: str, expected: bool
) -> None:
    """No burners and a merely inserted probe must not read as not cooking."""

    state = normalize_state(
        {
            "device_state": device_state,
            "cook_mode": cook_mode,
            "probes": [{"probe_number": 1, "probe_temp_c": 21.0, "state": "PROBED"}],
        },
        source="bluetooth",
        connected=True,
    )
    assert state["cooking"] is expected


def test_normalized_state_exposes_capability_driven_telemetry() -> None:
    state = normalize_state(
        {
            "target_cavity_temp_c": 135.0,
            "cook_mode": "smoke_boost",
            "simple_intensity": 7,
            "wifi_signal_strength": -61,
            "wifi_connection_status": "connected",
            "cloud_connection_status": "connected",
            "device_state": "active",
            "fuel_percent": 18,
            "fuel_level": "low",
            "software_version": "2.0.3_7398",
            "hardware_version": "rev-b",
            "probes": [
                {
                    "probe_number": 1,
                    "probe_type": "WIRELESS",
                    "state": "ACTIVE",
                    "battery_level": 72,
                    "ambient_temp_c": 38.5,
                    "case_temp_c": 41.0,
                    "time_remaining_s": 900,
                    "time_elapsed_s": 60,
                    "prompt_time_remaining_s": 30,
                    "prompt_time_elapsed_s": 5,
                    "serial_number": "SERIAL",
                    "sku": "SKU",
                }
            ],
            "timed_sessions": [
                {
                    "slot_number": 2,
                    "time_remaining_s": 600,
                    "time_elapsed_s": 120,
                    "state": "ACTIVE",
                }
            ],
            "timers": [
                {
                    "slot_number": 3,
                    "time_remaining_s": 300,
                    "time_elapsed_s": 30,
                    "state": "PAUSED",
                }
            ],
            "burners": [
                {
                    "number": 1,
                    "type": "gas_burner",
                    "state": "on",
                    "target_intensity": 8,
                    "actual_intensity": 6,
                    "flame_sensed": True,
                    "locked": False,
                }
            ],
        },
        source="cloud",
        connected=True,
    )

    assert state["target_grill_temperature"] == 135.0
    assert state["cook_mode"] == "smoke_boost"
    assert state["cook_intensity"] == 7
    assert state["wifi_signal_strength"] == -61
    assert state["fuel_percent"] == 18
    assert state["probe_1_battery"] == 72
    assert state["probe_1_ambient_temperature"] == 38.5
    assert state["probe_1_case_temperature"] == 41.0
    assert state["probe_1_time_remaining"] == 900
    assert state["reported_timed_session_numbers"] == (2,)
    assert state["timed_session_2_time_remaining"] == 600
    assert state["reported_timer_numbers"] == (3,)
    assert state["timer_3_time_remaining"] == 300
    assert state["reported_burner_numbers"] == (1,)
    assert state["burner_1_state"] == "on"
    assert state["burner_1_target_intensity"] == 8
    assert state["burner_1_actual_intensity"] == 6
    assert state["burner_1_flame_sensed"] is True
    assert state["burner_1_locked"] is False
    assert state["cooking"] is True


def test_sensor_surface_supports_bounded_probe_slots_and_last_update() -> None:
    descriptions = {description.key: description for description in SENSORS}
    probe_keys = {f"probe_{number}_temperature" for number in range(1, 17)}
    assert set(descriptions) == probe_keys | {
        "battery_level",
        "target_grill_temperature",
        "wifi_signal_strength",
        "wifi_connection_status",
        "cloud_connection_status",
        "device_state",
        "fuel_percent",
        "fuel_level",
        "cook_mode",
        "cook_intensity",
        "heating_status",
        "cleaning_time_remaining",
        "firmware_update_status",
        "grill_temperature",
        "last_successful_update",
    }
    assert len(probe_keys) == 16
    assert all(description.value_fn({}) is None for description in descriptions.values())


@pytest.mark.asyncio
async def test_sensor_platform_adds_grill_probe_and_last_update_entities(hass: object) -> None:
    listeners: list[object] = []
    coordinator = SimpleNamespace(
        data={},
        options=WeberOptions(),
        last_update_success=True,
        async_add_listener=lambda listener: listeners.append(listener) or MagicMock(),
    )
    entry = SimpleNamespace(
        runtime_data=SimpleNamespace(coordinator=coordinator),
        unique_id="AA:BB:CC:DD:EE:FF",
        entry_id="entry",
        title="Weber Connect Hub",
        data={"address": "AA:BB:CC:DD:EE:FF"},
        async_on_unload=MagicMock(),
    )
    batches: list[list[WeberSensor]] = []
    await async_setup_sensor_entry(
        hass,
        entry,
        lambda entities: batches.append(list(entities)),
    )
    assert len(batches) == 1
    assert {entity.entity_description.key for entity in batches[0]} == {
        "probe_1_temperature",
        "probe_2_temperature",
        "last_successful_update",
        "reading_status",
        "probe_1_reading_status",
        "probe_2_reading_status",
    }

    coordinator.data["grill_temperature"] = 121.5
    coordinator.data["battery_level"] = 64
    coordinator.data["is_charging"] = True
    coordinator.data["reported_probe_numbers"] = (1, 2, 4)
    listener = listeners[0]
    assert callable(listener)
    listener()
    listener()

    assert len(batches) == 2
    assert [entity.entity_description.key for entity in batches[1]] == [
        "battery_level",
        "grill_temperature",
        "probe_4_temperature",
        "probe_4_reading_status",
    ]

    coordinator.data["reported_probe_numbers"] = (1, 2, 3, 4)
    listener()
    listener()

    assert len(batches) == 3
    assert [entity.entity_description.key for entity in batches[2]] == [
        "probe_3_temperature",
        "probe_3_reading_status",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(("capability_count", "expected"), [(0, set()), (1, {1}), (2, {1, 2})])
async def test_initial_probe_entities_follow_reported_capability_count(
    hass: object, capability_count: int, expected: set[int]
) -> None:
    coordinator = SimpleNamespace(
        data={},
        options=WeberOptions(),
        last_update_success=True,
        async_add_listener=MagicMock(return_value=MagicMock()),
    )
    entry = SimpleNamespace(
        runtime_data=SimpleNamespace(coordinator=coordinator),
        unique_id="hub",
        entry_id="entry",
        title="Hub",
        data={
            "address": "AA:BB:CC:DD:EE:FF",
            "device_capabilities": {"probe_count": capability_count},
        },
        async_on_unload=MagicMock(),
    )
    batches: list[list[WeberSensor]] = []
    with (
        patch("custom_components.weber_connect.entity.er.async_get", return_value=object()),
        patch(
            "custom_components.weber_connect.entity.er.async_entries_for_config_entry",
            return_value=[],
        ),
    ):
        await async_setup_sensor_entry(hass, entry, lambda entities: batches.append(list(entities)))
    initial_numbers = {
        int(entity.entity_description.key.split("_")[1])
        for entity in batches[0]
        if entity.entity_description.key.startswith("probe_")
        and entity.entity_description.key.endswith("_temperature")
    }
    assert initial_numbers == expected

    late_numbers = (1, 2, 6) if capability_count == 0 else (6,)
    coordinator.data.update(
        {
            "reported_probe_numbers": (*late_numbers, True, 0, 17),
            **{f"probe_{number}_temperature": number * 10.0 for number in late_numbers},
        }
    )
    coordinator.async_add_listener.call_args.args[0]()
    assert {entity.entity_description.key for entity in batches[1]} == {
        key
        for number in late_numbers
        for key in (f"probe_{number}_temperature", f"probe_{number}_reading_status")
    }
    coordinator.async_add_listener.call_args.args[0]()
    assert len(batches) == 2


@pytest.mark.asyncio
async def test_sensor_platform_adds_all_reported_dynamic_telemetry(hass: object) -> None:
    coordinator = SimpleNamespace(
        data={
            "battery_level": 64,
            "grill_temperature": 121.5,
            "target_grill_temperature": 135.0,
            "wifi_signal_strength": -61,
            "wifi_connection_status": "connected",
            "cloud_connection_status": "connected",
            "device_state": "active",
            "fuel_percent": 18,
            "fuel_level": "low",
            "cook_mode": "smoke_boost",
            "cook_intensity": 7,
            "reported_probe_numbers": (1,),
            "probe_1_battery": 72,
            "probe_1_type": "WIRELESS",
            "probe_1_serial_number": "SERIAL",
            "probe_1_sku": "SKU",
            "probe_1_ambient_temperature": 38.5,
            "probe_1_case_temperature": 41.0,
            "probe_1_target_temperature": 50.0,
            "probe_1_target_lower_temperature": 40.0,
            "probe_1_target_upper_temperature": 60.0,
            "probe_1_time_remaining": 900,
            "probe_1_time_elapsed": 60,
            "probe_1_prompt_time_remaining": 30,
            "probe_1_prompt_time_elapsed": 5,
            "probe_1_state": "ACTIVE",
            "reported_timed_session_numbers": (2,),
            "timed_session_2_time_remaining": 600,
            "timed_session_2_time_elapsed": 120,
            "timed_session_2_state": "ACTIVE",
            "reported_timer_numbers": (3,),
            "timer_3_time_remaining": 300,
            "timer_3_time_elapsed": 30,
            "timer_3_state": "PAUSED",
            "reported_burner_numbers": (1,),
            "burner_1_state": "on",
            "burner_1_type": "gas_burner",
            "burner_1_target_intensity": 8,
            "burner_1_actual_intensity": 6,
            "burner_1_flame_sensed": True,
            "burner_1_locked": False,
        },
        options=WeberOptions(),
        last_update_success=True,
        async_add_listener=MagicMock(return_value=MagicMock()),
    )
    entry = SimpleNamespace(
        runtime_data=SimpleNamespace(coordinator=coordinator),
        unique_id="AA:BB:CC:DD:EE:FF",
        entry_id="entry",
        title="Weber Connect Hub",
        data={"address": "AA:BB:CC:DD:EE:FF"},
        async_on_unload=MagicMock(),
    )
    batches: list[list[WeberSensor]] = []

    await async_setup_sensor_entry(
        hass,
        entry,
        lambda entities: batches.append(list(entities)),
    )

    dynamic = {entity.entity_description.key: entity for entity in batches[1]}
    assert set(dynamic) == {
        "battery_level",
        "grill_temperature",
        "target_grill_temperature",
        "wifi_signal_strength",
        "wifi_connection_status",
        "cloud_connection_status",
        "device_state",
        "fuel_percent",
        "fuel_level",
        "cook_mode",
        "cook_intensity",
        "probe_1_battery",
        "probe_1_ambient_temperature",
        "probe_1_case_temperature",
        "probe_1_target_temperature",
        "probe_1_target_lower_temperature",
        "probe_1_target_upper_temperature",
        "probe_1_time_remaining",
        "timed_session_2_time_remaining",
        "timer_3_time_remaining",
        "burner_1_state",
        "burner_1_target_intensity",
    }
    for suffix, expected in (
        ("temperature", 50.0),
        ("lower_temperature", 40.0),
        ("upper_temperature", 60.0),
    ):
        key = f"probe_1_target_{suffix}"
        entity = dynamic[key]
        assert entity.native_value == expected
        assert entity.native_unit_of_measurement == "°C"
        coordinator.data[key] = None
        assert entity.native_value is None
    assert dynamic["probe_1_battery"].extra_state_attributes == {
        "probe_type": "WIRELESS",
        "sku": "SKU",
    }
    assert dynamic["probe_1_time_remaining"].extra_state_attributes == {
        "time_elapsed": 60,
        "prompt_time_remaining": 30,
        "prompt_time_elapsed": 5,
        "session_state": "ACTIVE",
    }
    assert dynamic["burner_1_state"].extra_state_attributes == {
        "burner_type": "gas_burner",
        "target_intensity": 8,
        "actual_intensity": 6,
        "flame_sensed": True,
        "locked": False,
    }


@pytest.mark.asyncio
async def test_sensor_platform_ignores_idle_probe_zero_countdown(hass: object) -> None:
    coordinator = SimpleNamespace(
        data={
            "reported_probe_numbers": (1,),
            "probe_1_time_remaining": 0,
            "probe_1_time_elapsed": 2_116,
            "probe_1_prompt_time_remaining": 0,
            "probe_1_prompt_time_elapsed": 0,
            "probe_1_state": "PROBED",
        },
        options=WeberOptions(),
        last_update_success=True,
        async_add_listener=MagicMock(return_value=MagicMock()),
    )
    entry = SimpleNamespace(
        runtime_data=SimpleNamespace(coordinator=coordinator),
        unique_id="AA:BB:CC:DD:EE:FF",
        entry_id="entry",
        title="Weber Connect Hub",
        data={"address": "AA:BB:CC:DD:EE:FF"},
        async_on_unload=MagicMock(),
    )
    batches: list[list[WeberSensor]] = []

    await async_setup_sensor_entry(
        hass,
        entry,
        lambda entities: batches.append(list(entities)),
    )

    assert all(
        entity.entity_description.key != "probe_1_time_remaining"
        for batch in batches
        for entity in batch
    )


@pytest.mark.asyncio
async def test_binary_sensor_platform_adds_connection_entity() -> None:
    coordinator = SimpleNamespace(
        data={"connected": True, "source": "cloud"},
        options=WeberOptions(),
        last_update_success=True,
        async_add_listener=MagicMock(return_value=MagicMock()),
    )
    entry = SimpleNamespace(
        runtime_data=SimpleNamespace(coordinator=coordinator),
        unique_id="AA:BB:CC:DD:EE:FF",
        entry_id="entry",
        title="Weber Connect Hub",
        data={"address": "AA:BB:CC:DD:EE:FF"},
        async_on_unload=MagicMock(),
    )
    batches: list[list[WeberConnectionBinarySensor]] = []
    await async_setup_binary_sensor_entry(
        SimpleNamespace(),
        entry,
        lambda entities: batches.append(list(entities)),
    )

    assert len(batches) == 1
    assert len(batches[0]) == 1
    entity = batches[0][0]
    assert entity.is_on is True
    assert entity.available is True
    assert entity.icon == "mdi:cloud-check-outline"
    assert entity.extra_state_attributes == {"connection_method": "Weber Cloud"}

    coordinator.data = {"connected": False, "source": "cloud"}
    assert entity.is_on is False
    assert entity.icon == "mdi:cloud-off-outline"

    coordinator.data = {"connected": True, "source": "bluetooth"}
    assert entity.is_on is True
    assert entity.icon == "mdi:bluetooth-connect"
    assert entity.extra_state_attributes == {"connection_method": "Bluetooth"}


@pytest.mark.asyncio
async def test_binary_sensor_platform_adds_charging_and_cooking_when_reported() -> None:
    listeners: list[object] = []
    coordinator = SimpleNamespace(
        data={
            "connected": True,
            "source": "cloud",
            "battery_level": 64,
            "is_charging": True,
            "cooking": True,
            "cook_mode": "smoke_boost",
        },
        options=WeberOptions(),
        last_update_success=True,
        async_add_listener=lambda listener: listeners.append(listener) or MagicMock(),
    )
    entry = SimpleNamespace(
        runtime_data=SimpleNamespace(coordinator=coordinator),
        unique_id="AA:BB:CC:DD:EE:FF",
        entry_id="entry",
        title="Weber Connect Hub",
        data={"address": "AA:BB:CC:DD:EE:FF"},
        async_on_unload=MagicMock(),
    )
    batches: list[list[object]] = []

    await async_setup_binary_sensor_entry(
        SimpleNamespace(),
        entry,
        lambda entities: batches.append(list(entities)),
    )

    assert len(batches) == 2
    charging = next(
        entity for entity in batches[1] if isinstance(entity, WeberChargingBinarySensor)
    )
    cooking = next(entity for entity in batches[1] if isinstance(entity, WeberCookingBinarySensor))
    assert charging.is_on is True
    assert charging.extra_state_attributes == {"battery_level": 64}
    assert cooking.is_on is True
    assert cooking.extra_state_attributes == {"cook_mode": "smoke_boost"}

    coordinator.data["is_charging"] = None
    coordinator.data["cooking"] = None
    assert charging.is_on is None
    assert cooking.is_on is None


def test_last_successful_update_is_an_always_visible_timestamp() -> None:
    timestamp = "2026-07-22T15:04:05+00:00"
    coordinator = SimpleNamespace(
        data={"last_successful_update": timestamp},
        options=WeberOptions(),
        last_update_success=False,
    )
    entry = SimpleNamespace(
        unique_id="AA:BB:CC:DD:EE:FF",
        entry_id="entry",
        title="Weber Connect Hub",
        data={"address": "AA:BB:CC:DD:EE:FF"},
    )
    description = next(row for row in SENSORS if row.key == "last_successful_update")
    entity = WeberSensor(coordinator, entry, description)

    assert entity.native_value == datetime.fromisoformat(timestamp)
    assert entity.available is True
    assert entity.extra_state_attributes is None


def test_grill_temperature_is_an_always_visible_measurement() -> None:
    coordinator = SimpleNamespace(
        data={"grill_temperature": 121.5},
        options=WeberOptions(),
        last_update_success=False,
    )
    entry = SimpleNamespace(
        unique_id="AA:BB:CC:DD:EE:FF",
        entry_id="entry",
        title="Weber Connect Hub",
        data={"address": "AA:BB:CC:DD:EE:FF"},
    )
    description = next(row for row in SENSORS if row.key == "grill_temperature")
    entity = WeberSensor(coordinator, entry, description)

    assert entity.native_value == 121.5
    assert entity.available is True
    assert entity.icon == "mdi:grill-outline"
    assert entity.extra_state_attributes is None

    coordinator.data["grill_temperature"] = None
    assert entity.native_value is None
    assert entity.available is True


def test_hub_battery_exposes_charge_level_and_charging_state() -> None:
    coordinator = SimpleNamespace(
        data={"battery_level": 64, "is_charging": True},
        options=WeberOptions(),
        last_update_success=True,
    )
    entry = SimpleNamespace(
        unique_id="AA:BB:CC:DD:EE:FF",
        entry_id="entry",
        title="Weber Connect Hub",
        data={"address": "AA:BB:CC:DD:EE:FF"},
    )
    description = next(row for row in SENSORS if row.key == "battery_level")
    entity = WeberSensor(coordinator, entry, description)

    assert entity.native_value == 64
    assert entity.extra_state_attributes == {"is_charging": True}


def test_invalid_hub_battery_values_normalize_to_unknown() -> None:
    for value in (True, -1, 101, "64"):
        state = normalize_state(
            {"battery_level": value, "is_charging": 1},
            source="cloud",
            connected=True,
        )
        assert state["battery_level"] is None
        assert state["is_charging"] is None


def test_named_probe_preserves_slot_and_single_entity_semantics() -> None:
    coordinator = SimpleNamespace(
        data={
            "probe_2_temperature": 25.0,
            "probe_2_battery": 87,
            "probe_2_state": "CONNECTED",
            "probe_2_type": "MEAT",
        },
        options=WeberOptions(probe_names=("", "Brisket", "", "")),
        last_update_success=True,
    )
    entry = SimpleNamespace(
        unique_id="AA:BB:CC:DD:EE:FF",
        entry_id="entry",
        title="Weber Connect Hub",
        data={"address": "AA:BB:CC:DD:EE:FF"},
    )
    description = next(row for row in SENSORS if row.key == "probe_2_temperature")
    entity = WeberSensor(coordinator, entry, description)

    assert entity.native_value == 25.0
    assert entity.entity_description.translation_key == "probe_temperature_named"
    assert entity.entity_description.translation_placeholders == {
        "nickname": "Brisket",
        "number": "2",
    }
    assert entity.extra_state_attributes == {
        "probe_number": 2,
        "probe_state": "CONNECTED",
        "probe_type": "MEAT",
        "battery_level": 87,
    }
    assert entity.icon == "mdi:thermometer-probe"
    coordinator.data["probe_2_temperature"] = None
    assert entity.native_value is None
    assert entity.available is True
    assert entity.icon == "mdi:thermometer-probe-off"


def test_idle_probe_is_unknown_even_when_transport_is_not_connected() -> None:
    coordinator = SimpleNamespace(
        data={},
        options=WeberOptions(),
        last_update_success=False,
    )
    entry = SimpleNamespace(
        unique_id="AA:BB:CC:DD:EE:FF",
        entry_id="entry",
        title="Weber Connect Hub",
        data={"address": "AA:BB:CC:DD:EE:FF"},
    )
    description = next(row for row in SENSORS if row.key == "probe_1_temperature")
    entity = WeberSensor(coordinator, entry, description)
    assert entity.available is True
    assert entity.native_value is None
    assert entity.icon == "mdi:thermometer-probe-off"


def test_options_have_one_transport_choice_and_stable_probe_names() -> None:
    defaults = WeberOptions.from_mapping({})
    assert defaults.connection_mode is ConnectionMode.PHONE_AND_HOME_ASSISTANT
    assert defaults.cloud_enabled is True
    assert set(defaults.as_dict()) == {CONF_CONNECTION, CONF_PROBES, CONF_CONTROLS}

    configured = WeberOptions.from_mapping(
        {
            CONF_CONNECTION: {
                CONF_CONNECTION_MODE: "home_assistant_only",
            },
            CONF_PROBES: {
                f"{CONF_PROBE_NAME_PREFIX}2": " Brisket ",
                f"{CONF_PROBE_NAME_PREFIX}6": " Ribs ",
            },
            "advanced": {"poll_seconds": "120", "local_fallback": True},
        }
    )
    assert configured.connection_mode is ConnectionMode.PHONE_AND_HOME_ASSISTANT
    assert configured.cloud_enabled is True
    assert configured.probe_name(2) == "Brisket"
    assert configured.probe_name(6) == "Ribs"
    assert "advanced" not in configured.as_dict()
    assert configured.as_dict()[CONF_PROBES][f"{CONF_PROBE_NAME_PREFIX}2"] == "Brisket"
    assert configured.as_dict()[CONF_PROBES][f"{CONF_PROBE_NAME_PREFIX}6"] == "Ribs"

    invalid = WeberOptions.from_mapping({CONF_CONNECTION: {CONF_CONNECTION_MODE: "invalid"}})
    assert invalid.connection_mode is ConnectionMode.PHONE_AND_HOME_ASSISTANT
    with pytest.raises(ValueError, match="between 1 and 16"):
        invalid.probe_name(17)


@pytest.mark.parametrize(
    ("raw", "connected", "last_update", "expected"),
    [
        (None, False, None, "waiting"),
        (None, False, "2026-09-04T12:00:00+00:00", "connection_lost"),
        ({"probes": []}, True, None, "no_reading"),
        ({"device_state": "off"}, True, None, "device_off"),
        ({"device_state": "idle"}, True, None, "no_reading"),
        ({"probes": [{"probe_number": 1, "probe_temp_c": 0.0}]}, True, None, "reading"),
    ],
)
def test_reading_status_does_not_infer_unplugged_or_sleeping(
    raw: dict | None, connected: bool, last_update: str | None, expected: str
) -> None:
    state = normalize_state(
        raw, source="cloud", connected=connected, last_successful_update=last_update
    )
    assert state["probe_1_reading_status"] == expected
    assert state["probe_1_state"] is None


def test_retained_sensor_exposes_connection_context_and_last_update() -> None:
    data = normalize_state(
        None, source="cloud", connected=False, last_successful_update="2026-09-04T12:00:00+00:00"
    )
    data["battery_level"] = 64
    coordinator = SimpleNamespace(data=data, options=WeberOptions(), last_update_success=True)
    entry = SimpleNamespace(
        unique_id="hub", entry_id="entry", title="Patio", data={"address": "AA:BB:CC:DD:EE:FF"}
    )
    descriptions = {row.key: row for row in SENSORS}
    for key in ("battery_level", "wifi_connection_status", "probe_1_temperature"):
        sensor = WeberSensor(coordinator, entry, descriptions[key])
        attributes = sensor.extra_state_attributes
        assert attributes["reading_status"] == "connection_lost"
        assert attributes["last_successful_update"] == "2026-09-04T12:00:00+00:00"
    assert WeberSensor(coordinator, entry, descriptions["battery_level"]).native_value == 64


@pytest.mark.parametrize("suffix", ["temperature", "reading_status"])
async def test_known_optional_probe_recovers_after_restart(hass: object, suffix: str) -> None:
    from homeassistant.helpers import entity_registry as er

    from tests_native.ha_testing import MockConfigEntry

    entry = MockConfigEntry(domain=DOMAIN, unique_id="hub", data={"address": "AA:BB:CC:DD:EE:FF"})
    entry.add_to_hass(hass)
    er.async_get(hass).async_get_or_create(
        "sensor", DOMAIN, f"hub_probe_4_{suffix}", config_entry=entry
    )
    listeners = []
    coordinator = SimpleNamespace(
        data=normalize_state(None, source="cloud", connected=False),
        options=WeberOptions(),
        last_update_success=True,
        async_add_listener=lambda listener: listeners.append(listener) or MagicMock(),
    )
    entry.runtime_data = SimpleNamespace(coordinator=coordinator)
    entities = []
    await async_setup_sensor_entry(hass, entry, lambda batch: entities.extend(batch))
    sensors = {entity.entity_description.key: entity for entity in entities}
    assert "probe_3_reading_status" not in sensors
    assert sensors["probe_4_reading_status"].available
    assert sensors["probe_4_reading_status"].native_value == "waiting"
    assert sensors["probe_4_temperature"].native_value is None
    for state, expected in (({}, "no_reading"), ({"device_state": "off"}, "device_off")):
        coordinator.data = normalize_state(state, source="cloud", connected=True)
        listeners[0]()
        assert sensors["probe_4_reading_status"].native_value == expected
    coordinator.data = normalize_state(
        {"probes": [{"probe_number": 4, "probe_temp_c": 25.0}]}, source="cloud", connected=True
    )
    listeners[0]()
    assert sensors["probe_4_temperature"].native_value == 25.0
    assert sensors["probe_4_reading_status"].native_value == "reading"
    assert len(entities) == len({entity.entity_description.key for entity in entities})
