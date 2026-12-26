"""Ordering of device cook reports using the device's boot counter and uptime."""

from __future__ import annotations


def clock_is_newer(
    boot: int | None,
    uptime: int | None,
    previous_boot: int | None,
    previous_uptime: int | None,
) -> bool:
    """Compare complete clocks. A lower boot count never proves freshness."""
    if boot is None or not uptime or previous_boot is None or not previous_uptime:
        return False
    return (boot, uptime) > (previous_boot, previous_uptime)
