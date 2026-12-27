"""Constants for the unofficial Weber Connect integration."""

from __future__ import annotations

from typing import Final

DOMAIN: Final = "weber_connect"
NAME: Final = "Weber Connect Unofficial"
MANUFACTURER: Final = "Weber"
# Defensive decoding ceiling, not a promise that an appliance has this many ports.
# Entities are created only for reported or previously registered physical slots.
MAX_PROBE_SLOTS: Final = 16
CLOUD_READING_MAX_AGE: Final = 30.0
PROBE_TARGET_FIELDS: Final = (
    "target_temperature",
    "target_lower_temperature",
    "target_upper_temperature",
)
CLOUD_OFFLINE_RETAINED_KEYS: Final = (
    "battery_level",
    "is_charging",
    "wifi_signal_strength",
    "wifi_connection_status",
    "last_reported_cloud_connection_status",
    "device_state",
)

CONF_COMPANION_ID: Final = "companion_id"
CONF_MESSAGE_VERSION: Final = "message_version"
CONF_CLOUD_PASSWORD: Final = "cloud_password"
CONF_APPLIANCE_ID: Final = "appliance_id"
CONF_TRANSPORT_FAMILY: Final = "transport_family"
CONF_VERIFY_GATT_FAMILY: Final = "verify_gatt_family"
CONF_MANUFACTURER_ID: Final = "manufacturer_id"
CONF_MANUFACTURER_SCHEMA: Final = "manufacturer_schema"
CONF_MODEL_ID: Final = "model_id"
CONF_PAIRING_KEY_REF: Final = "pairing_key_ref"
CONF_CAPABILITIES: Final = "device_capabilities"
CONF_ANSWERS_REQUESTS: Final = "answers_cloud_requests"

CONF_CONNECTION: Final = "connection"
CONF_CONNECTION_MODE: Final = "connection_mode"
CONF_PROBES: Final = "probes"
CONF_CONTROLS: Final = "controls"
CONF_CONTROL_ACCESS: Final = "access"
CONF_BURNER_OVERRIDE: Final = "burner_override"
CONF_PROBE_NAME_PREFIX: Final = "probe_name_"

WEBER_COMPANY_IDS: Final = frozenset({0x0DF2, 0x07C5})
CONTROL_PLATFORMS: Final = ("button", "number", "select", "switch", "text")
PLATFORMS: Final = (
    "binary_sensor",
    "button",
    "event",
    "number",
    "select",
    "sensor",
    "switch",
    "text",
)
