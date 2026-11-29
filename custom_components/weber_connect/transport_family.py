"""Evidence-based Weber Bluetooth family selection.

Advertisement identity and GATT shape select a protocol family. Catalogue names
alone never authorize a pairing exchange or decoding encrypted telemetry.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Any

from .const import WEBER_COMPANY_IDS
from .saber_frames import (
    APPLIANCE_SERVICE_UUID,
    COMMAND_UUID,
    NOTIFICATION_UUID,
    RESPONSE_UUID,
    SESSION_UUID,
)

JUNE_COMPANY_ID = 0x07C5
SILABS_COMPANY_ID = 0x0DF2
SILABS_OTA_SERVICE_UUID = "1d14d6ee-fd63-4fa1-bfa4-8f47b42119f0"
PORTABLE_SERVICE_UUID = "a9ad69c3-ef84-490c-9749-b93f9165b477"
PORTABLE_TEMPERATURE_UUID = "a0eb972a-6386-4f84-abf2-bcdb9b463908"
LEGACY_MODELS = {
    1: "saber",
    2: "smokefire",
    5: "pulse1000",
    6: "pulse2000",
    7: "spirit",
    8: "genesis",
    16: "smart_probe",
    17: "smart_wireless_probe",
}
PORTABLE_MODEL_IDS = frozenset({16, 17})
_WEBER_NAME_HINT = re.compile(
    r"^(?:weber(?: connect| smart| grill)?|connect hub|smokefire|searwood)(?:\b|[-_ ])",
    re.IGNORECASE,
)
_WEBER_SERVICES = frozenset({APPLIANCE_SERVICE_UUID, PORTABLE_SERVICE_UUID})


class TransportFamily(StrEnum):
    """Wire family, including states that still need controller evidence."""

    SABER = "saber"
    SILABS_UNRESOLVED = "silabs_unresolved"
    SILABS_APPLIANCE = "silabs_appliance"
    PORTABLE = "portable"
    UNKNOWN = "unknown"


class Qualification(StrEnum):
    """What the integration can honestly do with current evidence."""

    PAIRING_READY = "pairing_ready"
    NEEDS_GATT = "needs_gatt"
    NEEDS_SECURE_SESSION = "needs_secure_session"
    NEEDS_AUTHENTICATION = "needs_authentication"
    INVALID_ADVERTISEMENT = "invalid_advertisement"
    UNKNOWN_CONTROLLER = "unknown_controller"


@dataclass(frozen=True, slots=True)
class TransportEvidence:
    """Transient classification without serial numbers or packet contents."""

    family: TransportFamily
    qualification: Qualification
    company_id: int | None = None
    schema: int | None = None
    model_id: int | None = None
    model: str | None = None
    sku: str | None = None
    verify_gatt_family: bool = False
    gatt_markers: tuple[str, ...] | None = None


def classify_advertisement(manufacturer_data: dict[int, bytes] | None) -> TransportEvidence:
    """Parse the two company schemas without inferring a protocol from product names."""

    data = manufacturer_data or {}
    if JUNE_COMPANY_ID in data and SILABS_COMPANY_ID in data:
        return TransportEvidence(TransportFamily.UNKNOWN, Qualification.INVALID_ADVERTISEMENT)
    if JUNE_COMPANY_ID in data:
        payload = bytes(data[JUNE_COMPANY_ID])
        if len(payload) == 1:
            schema, model_id, sku = None, payload[0], None
        elif len(payload) >= 3:
            schema = payload[0]
            model_id = int.from_bytes(payload[1:3], "little")
            try:
                sku = payload[3:11].strip(b"\x00").decode("utf-8") or None
            except UnicodeDecodeError:
                return TransportEvidence(
                    TransportFamily.UNKNOWN, Qualification.INVALID_ADVERTISEMENT, JUNE_COMPANY_ID
                )
        else:
            return TransportEvidence(
                TransportFamily.UNKNOWN, Qualification.INVALID_ADVERTISEMENT, JUNE_COMPANY_ID
            )
        model = LEGACY_MODELS.get(model_id)
        if model is None:
            return TransportEvidence(
                TransportFamily.UNKNOWN,
                Qualification.NEEDS_GATT,
                JUNE_COMPANY_ID,
                schema,
                model_id,
                sku=sku,
                verify_gatt_family=True,
            )
        if model_id in PORTABLE_MODEL_IDS:
            return TransportEvidence(
                TransportFamily.PORTABLE,
                Qualification.NEEDS_GATT,
                JUNE_COMPANY_ID,
                schema,
                model_id,
                model,
                sku,
            )
        return TransportEvidence(
            TransportFamily.SABER,
            Qualification.PAIRING_READY,
            JUNE_COMPANY_ID,
            schema,
            model_id,
            model,
            sku,
        )
    if SILABS_COMPANY_ID in data:
        payload = bytes(data[SILABS_COMPANY_ID])
        if len(payload) < 13 or payload[0] > 3:
            return TransportEvidence(
                TransportFamily.UNKNOWN, Qualification.INVALID_ADVERTISEMENT, SILABS_COMPANY_ID
            )
        # Serial occupies bytes 1:9. Deliberately omit it from the result.
        return TransportEvidence(
            TransportFamily.SILABS_UNRESOLVED,
            Qualification.NEEDS_GATT,
            SILABS_COMPANY_ID,
            payload[0],
            sku=payload[9:13].hex().lstrip("0") or "0",
        )
    return TransportEvidence(
        TransportFamily.UNKNOWN, Qualification.NEEDS_GATT, verify_gatt_family=True
    )


def has_appliance_channels(services: dict[str, set[str]]) -> bool:
    """Check normalized GATT service and characteristic properties."""
    return (
        APPLIANCE_SERVICE_UUID in services
        and "write" in services.get(COMMAND_UUID, set())
        and bool(services.get(RESPONSE_UUID, set()) & {"read", "notify", "indicate"})
    )


def classify_service_shapes(
    evidence: TransportEvidence,
    services: dict[str, set[str]],
) -> TransportEvidence:
    """Qualify a controller from read-only GATT service properties."""

    if evidence.qualification is not Qualification.NEEDS_GATT:
        return evidence
    normalized = {uuid.lower(): properties for uuid, properties in services.items()}
    appliance = has_appliance_channels(normalized)
    temperature = normalized.get(PORTABLE_TEMPERATURE_UUID)
    portable = (
        PORTABLE_SERVICE_UUID in normalized
        and temperature is not None
        and bool(temperature & {"read", "notify", "indicate"})
    )
    if evidence.verify_gatt_family:
        # Shared channels carry either protocol. Require distinguishing GATT
        # evidence and reject any conflict with a previously selected family.
        saber_session = "write" in normalized.get(SESSION_UUID, set())
        saber_notifications = bool(
            normalized.get(NOTIFICATION_UUID, set()) & {"notify", "indicate"}
        )
        saber = saber_session and saber_notifications
        silabs = SILABS_OTA_SERVICE_UUID in normalized
        portable_service = PORTABLE_SERVICE_UUID in normalized
        markers = (
            ("appliance_channels", appliance),
            ("saber_session", saber_session),
            ("saber_notifications", saber_notifications),
            ("silabs_ota", silabs),
            ("portable_service", portable_service),
        )
        evidence = replace(
            evidence, gatt_markers=tuple(marker for marker, present in markers if present)
        )
        if portable and not appliance and not (saber_session or saber_notifications or silabs):
            return replace(
                evidence,
                family=TransportFamily.PORTABLE,
                qualification=Qualification.NEEDS_AUTHENTICATION,
            )
        conflicted = silabs and (saber_session or saber_notifications)
        if appliance and not portable_service and not conflicted and (saber or silabs):
            family = TransportFamily.SABER if saber else TransportFamily.SILABS_APPLIANCE
            if evidence.family in (TransportFamily.UNKNOWN, family) and (
                evidence.company_id != JUNE_COMPANY_ID or family is TransportFamily.SABER
            ):
                return replace(
                    evidence,
                    family=family,
                    qualification=Qualification.PAIRING_READY
                    if saber
                    else Qualification.NEEDS_SECURE_SESSION,
                )
        return replace(
            evidence, family=TransportFamily.UNKNOWN, qualification=Qualification.UNKNOWN_CONTROLLER
        )
    if (appliance == portable) or (evidence.family is TransportFamily.PORTABLE and appliance):
        return replace(
            evidence, family=TransportFamily.UNKNOWN, qualification=Qualification.UNKNOWN_CONTROLLER
        )
    return replace(
        evidence,
        family=TransportFamily.SILABS_APPLIANCE if appliance else TransportFamily.PORTABLE,
        qualification=Qualification.NEEDS_SECURE_SESSION
        if appliance
        else Qualification.NEEDS_AUTHENTICATION,
    )


def classify_discovery(info: Any, *, selected_by_user: bool = False) -> TransportEvidence | None:
    """Recognize a candidate and decide what must be checked before pairing."""

    manufacturer_data = getattr(info, "manufacturer_data", None) or {}
    name = str(getattr(info, "name", "") or "").strip()
    advertised_services = {uuid.lower() for uuid in getattr(info, "service_uuids", None) or ()}
    known_company = bool(WEBER_COMPANY_IDS.intersection(manufacturer_data))
    known_service = bool(_WEBER_SERVICES.intersection(advertised_services))
    if not (known_company or known_service or _WEBER_NAME_HINT.match(name) or selected_by_user):
        return None

    return classify_advertisement(manufacturer_data)
