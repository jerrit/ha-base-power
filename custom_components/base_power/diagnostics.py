"""Diagnostics for Base Power, with account and home details removed.

Download from the integration's menu and attach to a bug report. Tokens,
the email address, site and account ids, and Wi-Fi names are replaced with
"**REDACTED**".
"""

from __future__ import annotations

import time
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import CONF_EMAIL
from homeassistant.core import HomeAssistant

from .const import (
    CONF_CLIENT_TOKEN,
    CONF_SERVICE_LOCATION_ID,
    CONF_SESSION_ID,
    CONF_SESSION_JWT,
    CONF_SITE_LABEL,
    CONF_WIFI_SSID,
)
from .entity import BasePowerConfigEntry

TO_REDACT = {
    CONF_CLIENT_TOKEN,
    CONF_SESSION_ID,
    CONF_SESSION_JWT,
    CONF_EMAIL,
    CONF_SERVICE_LOCATION_ID,
    CONF_SITE_LABEL,
    CONF_WIFI_SSID,
    "account_id",
    "member_account_number",
    "scan",
    "ssid",
    "wifi_ssid",
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: BasePowerConfigEntry
) -> dict[str, Any]:
    """Return what the integration last read from Base."""
    coordinator = entry.runtime_data
    poll = coordinator._poll
    totals = coordinator._totals
    battery = coordinator._battery_energy
    mix = (poll.overview or {}).get("energy_mix_24h") or {}
    return {
        "entry": async_redact_data(
            {"data": dict(entry.data), "options": dict(entry.options)}, TO_REDACT
        ),
        "data": async_redact_data(coordinator.data or {}, TO_REDACT),
        "poll": {
            "has_numeric_id": poll.numeric_id is not None,
            "slow_failed": poll.slow_failed,
            "slow_failures": poll.slow_failures,
            "usage_source": poll.usage_source,
            "energy_source": poll.energy_source,
            "usage_failures": coordinator._usage_failures,
            "daily_energy_days": len(poll.daily_energy),
        },
        "reserve_estimate": coordinator._reserve.as_diagnostics(),
        "totals": {
            "home_kwh": totals.home_kwh,
            "solar_kwh": totals.solar_kwh,
            "hours_counted": len(totals.counted),
            "days_repaired": len(totals.repaired),
            "since": totals.since,
        },
        # Base's 24-hour figure counts only what the battery supplied to the
        # house. to_home_24h_kwh is our figure for the same thing and should
        # be close; discharged_24h_kwh also includes any export to the grid.
        # Hourly buckets, so the window edges differ a little.
        "battery_energy": {
            "supported": coordinator.battery_energy_supported,
            "discharged_kwh": battery.discharged_kwh,
            "charged_kwh": battery.charged_kwh,
            "discharged_24h_kwh": round(battery.discharged_since(time.time() - 86400), 3),
            "to_home_24h_kwh": round(battery.to_home_since(time.time() - 86400), 3),
            "base_battery_to_home_24h_kwh": mix.get("battery_to_home_kwh"),
            "counted_hours": round(battery.counted_seconds / 3600, 2),
            "skipped_hours": round(battery.skipped_seconds / 3600, 2),
            "since": battery.since,
        },
    }
