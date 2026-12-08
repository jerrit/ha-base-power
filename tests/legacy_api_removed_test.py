"""The integration keeps working if Base removes the rest of the older DashboardAPI.

Base app 1.16.0 calls only the dashboard.mobile.v2 services. The integration
still calls four older dashboard.DashboardAPI methods: GetDashboardRoot,
GetServiceStatus, GetHome, and GetAvailableLocations (discovery fallback).
Base removed the Mobile* methods soon after the app stopped using them, so
these are likely next.

A removed method answers HTTP 404. The client logs it once and returns the
empty parse from then on, so "removed" here means each of those calls gives
its empty result. "Failing" means each call raises, as during an outage of
just that API.
"""

from __future__ import annotations

import pytest
from homeassistant.config_entries import ConfigEntryState

from custom_components.base_power import api_v2
from custom_components.base_power.api import BasePowerApiClient

PREFIX = "base_power_loc_1"
LEGACY_CALLS = ("get_dashboard_root", "get_service_status", "get_home")


def _state(hass, platform: str, name: str) -> str:
    state = hass.states.get(f"{platform}.{PREFIX}_{name}")
    assert state is not None, f"{platform}.{PREFIX}_{name} does not exist"
    return state.state


def _remove_legacy_api(fake_api, mode: str) -> None:
    if mode == "removed":
        fake_api.dashboard = BasePowerApiClient._parse_get_dashboard_root(b"")
        fake_api.status = BasePowerApiClient._parse_service_status(b"")
        fake_api.home = api_v2.empty_home()
    else:
        fake_api.fail = set(LEGACY_CALLS)


@pytest.fixture(params=["removed", "failing"])
def legacy_mode(request) -> str:
    return request.param


async def test_live_sensors_work_without_the_legacy_api(
    hass, setup_integration, fake_api, legacy_mode
):
    _remove_legacy_api(fake_api, legacy_mode)
    entry = await setup_integration()
    assert entry.state is ConfigEntryState.LOADED

    # Voltage and Grid Power come from the v2 voltage series.
    assert _state(hass, "sensor", "grid_voltage") == "244.2"
    grid = hass.states.get(f"binary_sensor.{PREFIX}_grid_power")
    assert grid.state == "on"
    assert grid.attributes["voltage_source"] == "v2"
    # Power flow, backup time, and battery percent come from the v2 snapshot.
    assert _state(hass, "sensor", "power_from_grid") == "800"
    assert _state(hass, "sensor", "battery_level") == "81.4"
    assert _state(hass, "sensor", "battery_backup_time_current_load") == "20.5"
    assert _state(hass, "binary_sensor", "battery_connected") == "on"
    # Usage, billing, and the service date come from the v2 usage, billing,
    # and location calls.
    assert _state(hass, "sensor", "home_usage_total") == "2.0"
    assert _state(hass, "sensor", "last_bill_amount") == "188.53"
    assert _state(hass, "sensor", "next_service_visit") not in ("unknown", "unavailable")


async def test_site_details_come_from_the_location_without_the_legacy_api(
    hass, setup_integration, fake_api, legacy_mode
):
    _remove_legacy_api(fake_api, legacy_mode)
    fake_api.location["time_zone"] = "America/Denver"
    entry = await setup_integration()
    assert entry.runtime_data._time_zone() == "America/Denver"
    # The battery status falls back to the location's battery state.
    assert _state(hass, "sensor", "battery_status") == "Installed"


async def test_an_outage_is_seen_without_the_legacy_api(
    hass, setup_integration, fake_api, legacy_mode
):
    _remove_legacy_api(fake_api, legacy_mode)
    entry = await setup_integration()
    fake_api.snapshot["state"] = "outage"
    fake_api.snapshot["state_of_energy_percent"] = 63
    await entry.runtime_data.async_poll_grid_status()
    await hass.async_block_till_done()
    assert _state(hass, "binary_sensor", "grid_power") == "off"
    assert _state(hass, "sensor", "battery_state") == "outage"
    assert float(_state(hass, "sensor", "battery_level")) == 63


async def test_battery_connected_follows_the_snapshot_without_the_legacy_api(
    hass, setup_integration, fake_api, legacy_mode
):
    _remove_legacy_api(fake_api, legacy_mode)
    entry = await setup_integration()
    assert _state(hass, "binary_sensor", "battery_connected") == "on"
    fake_api.snapshot = {**api_v2.empty_snapshot(), "available": True, "state": "telemetry_unavailable"}
    await entry.runtime_data.async_poll_grid_status()
    await hass.async_block_till_done()
    assert _state(hass, "binary_sensor", "battery_connected") == "off"
