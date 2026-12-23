"""Runtime models for the unofficial Weber Connect integration."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class CompanionIdentity:
    """Private identity paired with a Weber hub."""

    companion_id: str
    public_key: str


@dataclass(frozen=True, slots=True)
class PairingResult:
    """Result of one physically confirmed pairing operation."""

    message_version: int
    appliance_id: str


@dataclass(frozen=True, slots=True)
class BluetoothFrameSummary:
    """Structural evidence only; never retain packet bytes or identities."""

    received_bytes: int
    transport_present: bool
    transport_length_ok: bool | None
    transport_has_extra: bool
    envelope_present: bool
    envelope_crc_ok: bool | None
    envelope_tail_ok: bool | None
    envelope_body_length: int | None
    envelope_has_nonzero_count: bool | None
    envelope_has_nonzero_check_byte: bool | None


@dataclass(frozen=True, slots=True)
class ServiceListSummary:
    """How one link's Bluetooth service list arrived; counts and flags only."""

    local_adapter: bool
    first_services: int
    first_complete: bool
    services: int
    complete: bool
    settled: bool
    link_lost: bool
    seconds: float
    missing: tuple[str, ...]


@dataclass(slots=True)
class WeberRuntimeData:
    """Objects owned by one Home Assistant config entry."""

    coordinator: Any
