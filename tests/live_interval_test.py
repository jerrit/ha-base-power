"""The live poll interval option, polling turned off, and manual refresh (issue #34).

- The 60-second timer polls only when the chosen interval is up.
- Off grid it polls every tick, whatever the option says.
- "Enable polling for updates" off stops the timer's polls.
- homeassistant.update_entity reads the live data, not only usage.
"""

from __future__ import annotations

import time

import pytest
from homeassistant.setup import async_setup_component

from custom_components.base_power import poll
from custom_components.base_power.const import (
    CONF_LIVE_INTERVAL,
    CONTEXT_HOLD_SECONDS,
    live_interval_seconds,
)

PREFIX = "base_power_loc_1"


@pytest.mark.parametrize(
    ("options", "seconds"),
    [
        ({}, 60),
        (None, 60),
        ({CONF_LIVE_INTERVAL: "300"}, 300),
        ({CONF_LIVE_INTERVAL: 900}, 900),
        ({CONF_LIVE_INTERVAL: "45"}, 60),
        ({CONF_LIVE_INTERVAL: "soon"}, 60),
        ({CONF_LIVE_INTERVAL: None}, 60),
    ],
)
def test_interval_option_falls_back_to_one_minute(options, seconds):
    assert live_interval_seconds(options) == seconds


def test_fifteen_minutes_is_about_13_calls_an_hour():
    assert round(poll.steady_state_calls_per_hour(), 1) == 125.3
    assert round(poll.steady_state_calls_per_hour(900), 1) == 13.3


async def _ticks(hass, coordinator, fake_api, clock, minutes: int) -> list[int]:
    """Run one timer tick a minute. Return the minutes that polled."""
    polled = []
    for minute in range(1, minutes + 1):
        clock["t"] += 60
        before = fake_api.calls.count("get_battery_snapshot")
        await coordinator.async_live_tick()
        await hass.async_block_till_done()
        if fake_api.calls.count("get_battery_snapshot") > before:
            polled.append(minute)
    return polled


def _fake_clock(coordinator) -> dict[str, float]:
    clock = {"t": time.monotonic()}
    coordinator._monotonic = lambda: clock["t"]
    coordinator._last_live_at = clock["t"]
    return clock


async def test_default_polls_every_minute(hass, setup_integration, fake_api):
    entry = await setup_integration()
    coordinator = entry.runtime_data
    clock = _fake_clock(coordinator)
    assert await _ticks(hass, coordinator, fake_api, clock, 3) == [1, 2, 3]


async def test_five_minute_interval_polls_every_fifth_tick(hass, setup_integration, fake_api):
    entry = await setup_integration(options={CONF_LIVE_INTERVAL: "300"})
    coordinator = entry.runtime_data
    clock = _fake_clock(coordinator)
    assert await _ticks(hass, coordinator, fake_api, clock, 11) == [5, 10]


async def test_off_grid_polls_every_minute_until_the_grid_returns(
    hass, setup_integration, fake_api
):
    entry = await setup_integration(options={CONF_LIVE_INTERVAL: "900"})
    coordinator = entry.runtime_data
    clock = _fake_clock(coordinator)
    assert await _ticks(hass, coordinator, fake_api, clock, 3) == []
    # The outage starts. The next scheduled poll (minute 15) finds it, and
    # every minute polls after that.
    fake_api.snapshot.update(state="outage")
    assert await _ticks(hass, coordinator, fake_api, clock, 14) == [12, 13, 14]
    assert hass.states.get(f"binary_sensor.{PREFIX}_grid_power").state == "off"
    # The grid is back. One more poll sees it, then the 15-minute pace resumes.
    fake_api.snapshot.update(state="on_grid")
    assert await _ticks(hass, coordinator, fake_api, clock, 16) == [1, 16]
    assert hass.states.get(f"binary_sensor.{PREFIX}_grid_power").state == "on"


async def test_polling_turned_off_stops_the_live_timer(hass, setup_integration, fake_api):
    entry = await setup_integration()
    hass.config_entries.async_update_entry(entry, pref_disable_polling=True)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data
    clock = _fake_clock(coordinator)
    fake_api.calls.clear()
    assert await _ticks(hass, coordinator, fake_api, clock, 5) == []
    assert fake_api.calls == []


async def test_update_entity_reads_the_live_data(hass, setup_integration, fake_api):
    entry = await setup_integration()
    assert await async_setup_component(hass, "homeassistant", {})
    fake_api.calls.clear()
    fake_api.snapshot.update(state="outage", state_of_energy_percent=63)
    await hass.services.async_call(
        "homeassistant",
        "update_entity",
        {"entity_id": f"sensor.{PREFIX}_battery_level"},
        blocking=True,
    )
    await hass.async_block_till_done()
    assert "get_battery_snapshot" in fake_api.calls
    assert "get_daily_overview" in fake_api.calls
    assert hass.states.get(f"sensor.{PREFIX}_battery_level").state == "63.0"
    assert hass.states.get(f"binary_sensor.{PREFIX}_grid_power").state == "off"
    # The manual poll counts as the latest one, and it found the outage.
    assert entry.runtime_data._off_grid is True


async def test_scheduled_usage_refresh_does_not_read_live_data(hass, setup_integration, fake_api):
    entry = await setup_integration()
    fake_api.calls.clear()
    await entry.runtime_data.async_refresh()
    assert "get_daily_overview" in fake_api.calls
    assert "get_battery_snapshot" not in fake_api.calls


async def test_a_longer_interval_holds_the_last_reading_through_one_miss(
    hass, setup_integration
):
    entry = await setup_integration()
    coordinator = entry.runtime_data
    assert coordinator._context_hold_seconds() == CONTEXT_HOLD_SECONDS
    hass.config_entries.async_update_entry(entry, options={CONF_LIVE_INTERVAL: "900"})
    assert coordinator._context_hold_seconds() == 960
