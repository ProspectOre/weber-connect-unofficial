"""Which product is paired. This is a label and never grants a control."""

from __future__ import annotations

import re

from homeassistant.config_entries import ConfigEntry

from .const import CONF_MODEL_ID

CONNECT_HUB = "Connect Smart Grilling Hub"
_LEGACY_MODEL_LABELS = {
    1: CONNECT_HUB,
    2: "SmokeFire",
    5: "Pulse 1000",
    6: "Pulse 2000",
    7: "Spirit Smart Grill",
    8: "Genesis Smart Grill",
}


_SEARWOOD_TITLE = re.compile(r"searwood (xl )?600(?:[ -][0-9a-f]{4})?", re.IGNORECASE)


def _is_smokefire_title(title: str) -> bool:
    normalized = title.casefold().strip()
    return normalized.startswith("smokefire") and (
        len(normalized) == len("smokefire") or not normalized[len("smokefire")].isalpha()
    )


def controller_model(entry: ConfigEntry) -> str:
    """Name the paired product. Some grills share the Connect Hub's model ID."""

    model_id_value = entry.data.get(CONF_MODEL_ID)
    model_id = model_id_value if type(model_id_value) is int else None
    title = entry.title.strip()
    searwood = _SEARWOOD_TITLE.fullmatch(title)
    if model_id in (None, 1) and searwood:
        return "Searwood XL 600" if searwood.group(1) else "Searwood 600"
    if model_id in (None, 1, 2) and _is_smokefire_title(title):
        return "SmokeFire"
    if model_id in _LEGACY_MODEL_LABELS:
        return _LEGACY_MODEL_LABELS[model_id]
    return "Weber Connect controller"
