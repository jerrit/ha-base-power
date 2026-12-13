"""Coordinator rules for v2 data. Needs Home Assistant installed; skipped otherwise.

- An off-grid battery snapshot turns Grid Power off. It never turns it on.
- Daily Battery to Home is 0 only when the 24-hour mix shows no battery use.
- A failed snapshot call clears the old state instead of keeping it.
"""

from __future__ import annotations

import asyncio
import importlib
import time
import types
from pathlib import Path

import pytest

pytest.importorskip("homeassistant")

from homeassistant.core import HomeAssistant
from homeassistant.helpers import frame

_ROOT = Path(__file__).resolve().parents[1]


def _modules():
    coordinator = importlib.import_module("custom_components.base_power.coordinator")
    api = importlib.import_module("custom_components.base_power.api")
    v2 = importlib.import_module("custom_components.base_power.api_v2")
    poll = importlib.import_module("custom_components.base_power.poll")
    return coordinator, api, v2, poll


def _grid(api, *, volts: float | None, outage: bool = False, storage_kw=None):
    context = api.BasePowerApiClient._empty_service_context()
    context.update(available=True, is_active_outage=outage, power_from_storage_kw=storage_kw)
    voltage = api.BasePowerApiClient._empty_grid_voltage()
    if volts is not None:
        voltage.update(available=True, voltage_volts=volts)
    return api.BasePowerApiClient.combine_grid_telemetry(context, voltage)


def _compose(
    snapshot_state=None,
    *,
    volts=245.0,
    mix=None,
    energy_battery=None,
    energy_solar=0.0,
    energy_grid=6.8,
    fail_snapshot=False,
    storage_kw=None,
    support_intervals=None,
):
    coordinator_mod, api, v2, poll = _modules()

    async def run():
        hass = HomeAssistant(str(_ROOT))
        frame.async_setup(hass)
        try:
            coordinator = coordinator_mod.BasePowerCoordinator.__new__(
                coordinator_mod.BasePowerCoordinator
            )
            coordinator.hass = hass
            coordinator._config_entry = types.SimpleNamespace(options={})
            coordinator._prev_soc = None
            coordinator._poll = poll.PollState()
            coordinator._totals = coordinator_mod.EnergyTotals()
            coordinator._totals_store = None
            coordinator._reserve = coordinator_mod.ReserveEstimate()
            coordinator._battery_energy = coordinator_mod.BatteryEnergy()
            coordinator._reserve_store = None
            coordinator._reserve_seen_at = None
            coordinator._poll.energy = {
                "grid_to_home_kwh": energy_grid,
                "solar_to_home_kwh": energy_solar,
                "battery_to_home_kwh": energy_battery,
            }
            overview = v2.empty_overview()
            if mix is not None:
                overview.update(available=True, energy_mix_24h=mix)
            if support_intervals is not None:
                overview.update(available=True, grid_support=support_intervals)
            coordinator._poll.overview = overview
            coordinator._grid = _grid(api, volts=volts, storage_kw=storage_kw)
            coordinator.service_location_id = "loc-1"
            snapshot = v2.empty_snapshot()
            if snapshot_state:
                snapshot.update(available=True, state=snapshot_state)

            async def get_battery_snapshot(address):
                if fail_snapshot:
                    raise ConnectionError("down")
                return snapshot

            coordinator.api = types.SimpleNamespace(get_battery_snapshot=get_battery_snapshot)
            coordinator._snapshot = v2.empty_snapshot()
            coordinator._snapshot.update(available=True, state="outage")  # stale state
            coordinator._snapshot = await coordinator._async_fetch_snapshot()
            return coordinator._compose()
        finally:
            await hass.async_stop(force=True)

    return asyncio.run(run())


@pytest.mark.parametrize("state", ["outage", "no_home_power", "overcurrent", "overcurrent_standby"])
def test_off_grid_snapshot_turns_grid_power_off(state):
    data = _compose(state, volts=245.0)
    assert data["grid"]["grid_is_up"] is False
    assert data["snapshot"]["state"] == state


def test_on_grid_snapshot_does_not_turn_grid_power_on():
    assert _compose("on_grid", volts=245.0)["grid"]["grid_is_up"] is True
    # Voltage between the thresholds stays unknown even if the snapshot says on grid.
    assert _compose("on_grid", volts=75.0)["grid"]["grid_is_up"] is None
    assert _compose("on_grid", volts=0.0)["grid"]["grid_is_up"] is False


def test_failed_snapshot_clears_the_old_outage():
    data = _compose("outage", volts=245.0, fail_snapshot=True)
    assert data["snapshot"]["state"] is None
    assert data["grid"]["grid_is_up"] is True


def test_battery_to_home_is_zero_only_when_the_24h_mix_is_zero():
    zero = {"grid_to_home_kwh": 32.0, "solar_to_home_kwh": 0.0, "battery_to_home_kwh": 0.0}
    used = {"grid_to_home_kwh": 30.0, "solar_to_home_kwh": 0.0, "battery_to_home_kwh": 2.0}
    assert _compose("on_grid", mix=zero)["energy"]["battery_to_home_kwh"] == 0.0
    assert _compose("on_grid", mix=used)["energy"]["battery_to_home_kwh"] is None
    assert _compose("on_grid", mix=None)["energy"]["battery_to_home_kwh"] is None
    # A real daily value from usage energy is never replaced.
    assert _compose("on_grid", mix=zero, energy_battery=1.5)["energy"]["battery_to_home_kwh"] == 1.5


def test_total_home_energy_does_not_change_when_battery_is_filled_with_zero():
    zero = {"grid_to_home_kwh": 32.0, "solar_to_home_kwh": 0.0, "battery_to_home_kwh": 0.0}
    data = _compose("on_grid", mix=zero)
    assert data["derived"]["total_home_kwh"] == 6.8


def test_total_home_energy_does_not_count_solar_twice():
    # Home load is 6.8 kWh, 2.0 of it from solar. The total stays 6.8.
    data = _compose("on_grid", energy_solar=2.0, energy_battery=1.4)
    assert data["derived"]["total_home_kwh"] == 6.8
    assert data["derived"]["self_sufficiency_percent"] == 50.0


def test_day_start_shows_zero_not_unknown():
    # Just after midnight the day is reset to 0 kWh before Base posts an hour.
    data = _compose("on_grid", energy_grid=0.0)
    assert data["derived"]["total_home_kwh"] == 0.0
    assert data["derived"]["self_sufficiency_percent"] == 0.0


def test_missing_home_usage_is_unknown():
    data = _compose("on_grid", energy_grid=None)
    assert data["derived"]["total_home_kwh"] is None
    assert data["derived"]["self_sufficiency_percent"] is None


def test_solar_noise_does_not_mean_the_site_has_solar():
    """Issue #26: a site without panels reported 0.0001 kWh of solar every hour."""
    assert _compose("on_grid", energy_solar=0.002)["dashboard"]["has_solar"] is False
    assert _compose("on_grid", energy_solar=0.5)["dashboard"]["has_solar"] is True


def test_self_sufficiency_is_unknown_when_battery_energy_is_unknown():
    # The battery covered part of the day but Base gave no daily split.
    used = {"grid_to_home_kwh": 30.0, "solar_to_home_kwh": 0.0, "battery_to_home_kwh": 2.0}
    data = _compose("on_grid", mix=used)
    assert data["energy"]["battery_to_home_kwh"] is None
    assert data["derived"]["self_sufficiency_percent"] is None


def test_self_sufficiency_caps_at_100_when_solar_exports():
    data = _compose("on_grid", energy_solar=9.0)
    assert data["derived"]["self_sufficiency_percent"] == 100.0


# --- snapshot cadence and voltage fallback -------------------------------------


class FakeApi:
    """Records calls. Each response can be changed between polls."""

    def __init__(self, api_mod, v2):
        self._api = api_mod.BasePowerApiClient
        self._v2 = v2
        self.calls: list[str] = []
        self.status = {"available": True, "is_active_outage": False, "gateway_connected": True}
        self.voltage: float | None = 245.0
        self.fail_status = False
        self.v2_voltage: float | None = 244.8
        self.snapshot_state = "on_grid"
        self.snapshot_extra: dict = {}
        self.fail_snapshot = False

    combine_grid_telemetry = None  # set in _coordinator below

    async def get_service_status(self, numeric_id):
        self.calls.append("ServiceStatus")
        if self.fail_status:
            raise ConnectionError("down")
        status = self._api._parse_service_status(b"")
        status.update(self.status)
        status["voltage_volts"] = self.voltage
        return status

    async def get_recent_grid_voltage(self, address):
        self.calls.append("RecentGridVoltage")
        voltage = self._api._empty_grid_voltage()
        if self.v2_voltage is not None:
            voltage.update(available=True, voltage_volts=self.v2_voltage, voltage_samples=1)
        return voltage

    async def get_battery_snapshot(self, address):
        self.calls.append("Snapshot")
        if self.fail_snapshot:
            raise ConnectionError("down")
        snapshot = self._v2.empty_snapshot()
        snapshot.update(available=True, state=self.snapshot_state, **self.snapshot_extra)
        return snapshot


async def _coordinator(hass):
    coordinator_mod, api, v2, poll = _modules()
    coordinator = coordinator_mod.BasePowerCoordinator.__new__(coordinator_mod.BasePowerCoordinator)
    coordinator_mod.DataUpdateCoordinator.__init__(
        coordinator, hass, coordinator_mod._LOGGER, config_entry=None, name="Base Power",
        update_interval=coordinator_mod.timedelta(seconds=900),
    )
    fake = FakeApi(api, v2)
    fake.combine_grid_telemetry = api.BasePowerApiClient.combine_grid_telemetry
    fake._empty_service_context = api.BasePowerApiClient._empty_service_context
    fake._empty_grid_voltage = api.BasePowerApiClient._empty_grid_voltage
    fake._parse_service_status = api.BasePowerApiClient._parse_service_status
    coordinator.api = fake
    coordinator.service_location_id = "loc-1"
    coordinator._config_entry = types.SimpleNamespace(options={})
    coordinator._prev_soc = None
    coordinator._poll = poll.PollState()
    coordinator._totals = coordinator_mod.EnergyTotals()
    coordinator._totals_store = None
    coordinator._reserve = coordinator_mod.ReserveEstimate()
    coordinator._battery_energy = coordinator_mod.BatteryEnergy()
    coordinator._reserve_store = None
    coordinator._reserve_seen_at = None
    coordinator._poll.numeric_id = 7
    coordinator._poll.mark_slow(coordinator._monotonic())
    coordinator._grid = _grid(api, volts=245.0)
    coordinator._snapshot = v2.empty_snapshot()
    coordinator.data = {"seed": True}

    async def no_auth():
        return None

    coordinator._async_ensure_jwt = no_auth
    return coordinator, fake


def _run_polls(setup, polls: int, numeric_id: int | None = 7):
    async def run():
        hass = HomeAssistant(str(_ROOT))
        frame.async_setup(hass)
        try:
            coordinator, fake = await _coordinator(hass)
            coordinator._poll.numeric_id = numeric_id
            setup(fake)
            results = []
            for _ in range(polls):
                fake.calls.clear()
                await coordinator.async_poll_grid_status()
                results.append((list(fake.calls), dict(coordinator.data)))
            return results
        finally:
            await hass.async_stop(force=True)

    return asyncio.run(run())


_LIVE_SNAPSHOT = {
    "backup_hours": 18.0,
    "backup_hours_750w": 30.0,
    "power_flow": {"from_grid_kw": 1.4, "from_storage_kw": 0.0, "from_solar_kw": 0.0,
                   "non_solar_to_home_kw": 1.4, "to_home_kw": 1.4},
}


def _context_polls(hass_steps, *, snapshot_only=False):
    """Run polls with a fake clock. Each step is (seconds since start, live calls fail).

    With snapshot_only, only the snapshot fails and ServiceStatus keeps answering.
    """

    async def run():
        hass = HomeAssistant(str(_ROOT))
        frame.async_setup(hass)
        try:
            coordinator, fake = await _coordinator(hass)
            fake.snapshot_extra = dict(_LIVE_SNAPSHOT)
            clock = {"t": 1000.0}
            coordinator._monotonic = lambda: clock["t"]
            out = []
            for at, fails in hass_steps:
                clock["t"] = 1000.0 + at
                fake.fail_status = fails and not snapshot_only
                fake.fail_snapshot = fails
                await coordinator.async_poll_grid_status()
                out.append(coordinator.data)
            return out
        finally:
            await hass.async_stop(force=True)

    return asyncio.run(run())


def test_one_missed_live_poll_keeps_the_last_reading():
    grids = [d["grid"] for d in _context_polls([(0, False), (60, True), (120, False)])]
    assert [g["power_to_home_kw"] for g in grids] == [1.4, 1.4, 1.4]
    assert [g["backup_hours_750w"] for g in grids] == [30.0, 30.0, 30.0]


def test_live_poll_down_for_minutes_goes_unknown():
    grids = [d["grid"] for d in _context_polls([(0, False), (60, True), (180, True), (240, True)])]
    assert grids[2]["power_to_home_kw"] == 1.4  # 3 minutes: still held
    assert grids[3]["power_to_home_kw"] is None
    assert grids[3]["backup_hours_750w"] is None


def test_no_held_context_before_the_first_good_one():
    grids = [d["grid"] for d in _context_polls([(0, True)])]
    assert grids[0]["power_to_home_kw"] is None


def test_a_missed_snapshot_alone_keeps_the_last_power_readings():
    """Issue #38: ServiceStatus answers, so only the snapshot readings need holding."""
    data = _context_polls([(0, False), (60, True), (120, False)], snapshot_only=True)
    assert [d["grid"]["power_from_grid_kw"] for d in data] == [1.4, 1.4, 1.4]
    assert [d["grid"]["power_from_storage_kw"] for d in data] == [0.0, 0.0, 0.0]
    assert [d["derived"]["backup_hours"] for d in data] == [18.0, 18.0, 18.0]
    # The state is not held, so a past outage cannot keep Grid Power off.
    assert data[1]["snapshot"]["state"] is None
    assert data[1]["grid"]["grid_is_up"] is True


def test_snapshot_down_for_minutes_goes_unknown():
    data = _context_polls(
        [(0, False), (60, True), (180, True), (240, True)], snapshot_only=True
    )
    assert data[2]["grid"]["power_from_grid_kw"] == 1.4  # 3 minutes: still held
    assert data[3]["grid"]["power_from_grid_kw"] is None
    assert data[3]["grid"]["backup_hours_750w"] is None


def test_a_held_snapshot_does_not_keep_an_outage():
    async def run():
        hass = HomeAssistant(str(_ROOT))
        frame.async_setup(hass)
        try:
            coordinator, fake = await _coordinator(hass)
            fake.snapshot_extra = dict(_LIVE_SNAPSHOT)
            fake.snapshot_state = "outage"
            clock = {"t": 1000.0}
            coordinator._monotonic = lambda: clock["t"]
            await coordinator.async_poll_grid_status()
            assert coordinator.data["grid"]["grid_is_up"] is False
            clock["t"] += 60
            fake.fail_snapshot = True
            await coordinator.async_poll_grid_status()
            return coordinator.data
        finally:
            await hass.async_stop(force=True)

    data = asyncio.run(run())
    assert data["grid"]["grid_is_up"] is True
    assert data["grid"]["power_from_grid_kw"] == 1.4


def test_the_snapshot_runs_on_every_poll():
    """It is the only source of live power since Base retired ServiceContext."""
    results = _run_polls(lambda fake: None, 3)
    assert all(calls[:2] == ["Snapshot", "ServiceStatus"] for calls, _ in results)


def test_snapshot_power_flow_fills_the_live_readings():
    _calls, data = _run_polls(lambda fake: setattr(fake, "snapshot_extra", dict(_LIVE_SNAPSHOT)), 1)[0]
    assert data["grid"]["power_from_grid_kw"] == 1.4
    assert data["grid"]["power_to_home_kw"] == 1.4
    assert data["derived"]["backup_hours"] == 18.0
    assert data["derived"]["current_power_watts"] == 1400


def test_an_off_grid_snapshot_in_the_live_poll_turns_grid_power_off():
    results = _run_polls(lambda fake: setattr(fake, "snapshot_state", "overcurrent"), 2)
    assert results[-1][1]["grid"]["grid_is_up"] is False


def test_a_failing_snapshot_leaves_grid_power_to_the_voltage():
    _calls, data = _run_polls(lambda fake: setattr(fake, "fail_snapshot", True), 1)[0]
    assert data["grid"]["grid_is_up"] is True
    assert data["grid"]["power_to_home_kw"] is None


def test_service_status_voltage_is_used_without_calling_v2():
    results = _run_polls(lambda fake: None, 2)
    for calls, data in results:
        assert "RecentGridVoltage" not in calls
        assert data["grid"]["voltage_volts"] == 245.0
        assert data["sources"]["voltage"] == "service_status"


def test_v2_voltage_fills_in_when_service_status_has_none_or_fails():
    for setup in (lambda fake: setattr(fake, "voltage", None),
                  lambda fake: setattr(fake, "fail_status", True)):
        calls, data = _run_polls(setup, 1)[0]
        assert calls[:3] == ["Snapshot", "ServiceStatus", "RecentGridVoltage"]
        assert data["grid"]["voltage_volts"] == 244.8
        assert data["grid"]["grid_is_up"] is True
        assert data["sources"]["voltage"] == "v2"


def test_without_a_numeric_id_only_the_v2_calls_run():
    """Issue #30: the live poll used to stop here."""
    calls, data = _run_polls(lambda fake: None, 1, numeric_id=None)[0]
    assert calls[:2] == ["Snapshot", "RecentGridVoltage"]
    assert "ServiceStatus" not in calls
    assert data["grid"]["grid_is_up"] is True


def test_no_voltage_from_either_api_stays_unknown():
    def none(fake):
        fake.voltage = None
        fake.v2_voltage = None

    _calls, data = _run_polls(none, 1)[0]
    assert data["grid"]["voltage_volts"] is None
    assert data["grid"]["grid_is_up"] is None
    assert data["sources"]["voltage"] is None


def test_the_outage_flag_turns_grid_power_off():
    def outage(fake):
        fake.status = {"available": True, "is_active_outage": True}

    _calls, data = _run_polls(outage, 1)[0]
    assert data["grid"]["grid_is_up"] is False


def test_grid_power_data_records_the_battery_state_behind_an_off_state():
    data = _compose("overcurrent", volts=245.0)
    assert data["grid"]["grid_is_up"] is False
    assert data["grid"]["battery_state"] == "overcurrent"
    assert data["grid"]["voltage_volts"] == 245.0
    assert _compose("on_grid")["grid"]["battery_state"] == "on_grid"


def _capacity(options, sku, batteries=None, hours=None, home=None):
    coordinator_mod, api, v2, poll = _modules()

    async def run():
        hass = HomeAssistant(str(_ROOT))
        frame.async_setup(hass)
        try:
            coordinator = coordinator_mod.BasePowerCoordinator.__new__(coordinator_mod.BasePowerCoordinator)
            coordinator.hass = hass
            coordinator._config_entry = types.SimpleNamespace(options=options)
            coordinator._prev_soc = None
            coordinator._poll = poll.PollState()
            coordinator._totals = coordinator_mod.EnergyTotals()
            coordinator._totals_store = None
            coordinator._reserve = coordinator_mod.ReserveEstimate()
            coordinator._battery_energy = coordinator_mod.BatteryEnergy()
            coordinator._reserve_store = None
            coordinator._reserve_seen_at = None
            if home is not None:
                coordinator._poll.home = dict(v2.empty_home(), available=True, **home)
            coordinator._poll.battery_account = {"plan_name": None, "hardware_sku": sku,
                                                 "equipment_description": None}
            if batteries is not None:
                coordinator._poll.location = dict(v2.empty_location(), available=True,
                                                  batteries=batteries)
            if hours is not None:
                coordinator._poll.overview = dict(v2.empty_overview(), available=True, hours=hours)
                coordinator._update_totals()
            coordinator._grid = _grid(api, volts=245.0)
            coordinator._snapshot = v2.empty_snapshot()
            data = coordinator._compose()
            if hours is not None:
                return data["derived"]
            return data["dashboard"], data["derived"]["capacity_kwh"]
        finally:
            await hass.async_stop(force=True)

    return asyncio.run(run())


def test_known_sku_wins_over_a_saved_capacity():
    # A Core owner who saved the pre-filled 25 kWh still gets their real size.
    dashboard, kwh = _capacity({"battery_capacity": "25 kWh (1 unit)"}, "BASE1_DUAL")
    assert (kwh, dashboard["battery_count"], dashboard["capacity_source"]) == (78.4, 2, "sku")
    dashboard, kwh = _capacity({"battery_count_override": 2}, "GRO_SINGLE")
    assert (kwh, dashboard["capacity_source"]) == (25, "sku")


def test_saved_capacity_covers_an_unknown_or_missing_sku():
    for sku in ("SOMETHING_NEW", "NO_BATTERY", None):
        # The rounded label older versions saved now means Base's exact size.
        dashboard, kwh = _capacity({"battery_capacity": "80 kWh (2 Core)"}, sku)
        assert (kwh, dashboard["battery_count"], dashboard["capacity_source"]) == (
            78.4, 2, "option"
        )
        assert dashboard["detected_capacity_kwh"] is None
    dashboard, kwh = _capacity({"battery_count_override": 2}, None)
    assert (kwh, dashboard["capacity_source"]) == (50, "option")


def test_known_sku_fills_capacity_when_no_option_was_saved():
    dashboard, kwh = _capacity({}, "GRO_SINGLE")
    assert (kwh, dashboard["battery_count"], dashboard["capacity_source"]) == (25, 1, "sku")
    assert dashboard["hardware_sku"] == "GRO_SINGLE"
    dashboard, kwh = _capacity({}, "GRO_DUAL")
    assert (kwh, dashboard["battery_count"], dashboard["capacity_source"]) == (50, 2, "sku")


def test_wall_and_core_skus_fill_capacity():
    cases = {
        "GRO_WALL": (20, 1),
        "BASE1_SINGLE": (39.2, 1),
        "BASE1_DUAL": (78.4, 2),
    }
    for sku, (want_kwh, want_units) in cases.items():
        dashboard, kwh = _capacity({}, sku)
        assert (kwh, dashboard["battery_count"], dashboard["capacity_source"]) == (want_kwh, want_units, "sku")
        assert dashboard["detected_capacity_kwh"] == want_kwh


def test_wall_option_applies_without_a_sku():
    dashboard, kwh = _capacity({"battery_capacity": "20 kWh (1 Wall)"}, None)
    assert (kwh, dashboard["battery_count"], dashboard["capacity_source"]) == (20, 1, "option")


def test_unknown_or_missing_sku_uses_the_default():
    for sku in ("SOMETHING_NEW", "NO_BATTERY", None):
        dashboard, kwh = _capacity({}, sku)
        assert (kwh, dashboard["capacity_source"]) == (25, "default")
        assert dashboard["detected_capacity_kwh"] is None


# --- grid support detection ---------------------------------------------------


def test_battery_powering_the_home_on_grid_is_grid_support():
    # The reported case: app says grid support is active, event list has not caught up.
    data = _compose("on_grid", storage_kw=5.6, support_intervals=[])
    assert data["derived"]["grid_support_active"] is True
    assert data["derived"]["grid_support_source"] == "battery_power"
    assert data["grid"]["grid_is_up"] is True


def test_idle_battery_with_no_event_is_not_grid_support():
    data = _compose("on_grid", storage_kw=0.05, support_intervals=[])
    assert data["derived"]["grid_support_active"] is False
    assert data["derived"]["grid_support_source"] is None


def test_battery_during_an_outage_is_not_grid_support():
    data = _compose("outage", storage_kw=3.0, support_intervals=[])
    assert data["grid"]["grid_is_up"] is False
    assert data["derived"]["grid_support_active"] is False


def test_event_list_still_turns_grid_support_on():
    now = int(time.time())
    data = _compose("on_grid", storage_kw=0.0, support_intervals=[{"start": now - 60, "end": None}])
    assert data["derived"]["grid_support_active"] is True
    assert data["derived"]["grid_support_source"] == "event_list"


def test_grid_support_is_unknown_without_any_data():
    data = _compose("on_grid", storage_kw=None)
    assert data["derived"]["grid_support_active"] is None


def _models(*pairs):
    return [{"generation": g, "variant": v} for g, v in pairs]


def test_battery_model_fills_capacity_without_a_sku():
    dashboard, kwh = _capacity({"battery_capacity": "25 kWh (1 unit)"}, None, _models(("GEN1", "DUAL")))
    assert (kwh, dashboard["battery_count"], dashboard["capacity_source"]) == (50, 2, "model")
    dashboard, kwh = _capacity({}, None, _models(("GEN1", "SINGLE"), ("GEN1", "SINGLE")))
    assert (kwh, dashboard["battery_count"], dashboard["capacity_source"]) == (50, 2, "model")
    dashboard, kwh = _capacity({}, None, _models(("GEN1", "WALL")))
    assert (kwh, dashboard["capacity_source"]) == (20, "model")


def test_known_sku_wins_over_the_battery_model():
    dashboard, kwh = _capacity({}, "GRO_SINGLE", _models(("GEN1", "DUAL")))
    assert (kwh, dashboard["capacity_source"], dashboard["model_capacity_kwh"]) == (25, "sku", 50)


def test_unconfirmed_models_fall_back_to_the_saved_capacity():
    for models in (_models(("GEN4", "SINGLE")), _models(("GEN1", "SINGLE"), (None, None)), []):
        dashboard, kwh = _capacity({"battery_capacity": "39.2 kWh (1 Core)"}, None, models)
        assert (kwh, dashboard["capacity_source"]) == (39.2, "option")
        assert dashboard["model_capacity_kwh"] is None


def test_gen3_single_is_a_base_core():
    """Confirmed by an owner with BASE1_SINGLE (issue #26)."""
    dashboard, kwh = _capacity({"battery_capacity": "25 kWh (1 unit)"}, None, _models(("GEN3", "SINGLE")))
    assert (kwh, dashboard["battery_count"], dashboard["capacity_source"]) == (39.2, 1, "model")


def test_running_totals_include_every_hour_and_start_unknown():
    derived = _capacity({}, "GRO_SINGLE", hours=[])
    assert derived["home_usage_total_kwh"] is None
    derived = _capacity({}, "GRO_SINGLE", hours=[
        {"start": 1_800_000_000 - 3600, "home_kwh": 1.3, "solar_kwh": 0.0},
        {"start": 1_800_000_000, "home_kwh": 0.7, "solar_kwh": 0.25},
    ])
    assert (derived["home_usage_total_kwh"], derived["solar_total_kwh"]) == (2.0, 0.25)


def test_unknown_hardware_logs_one_warning(caplog):
    coordinator_mod = _modules()[0]
    coordinator = coordinator_mod.BasePowerCoordinator.__new__(coordinator_mod.BasePowerCoordinator)
    gen3 = [{"generation": "GEN3", "variant": "SINGLE", "generation_code": 2, "variant_code": 1}]
    with caplog.at_level("WARNING"):
        for _ in range(3):
            coordinator._warn_unknown_hardware(None, None, gen3, None, "option")
        coordinator._warn_unknown_hardware("GRO_SINGLE", (1, 25), gen3, None, "option")
        coordinator._warn_unknown_hardware(None, None, [], None, "option")
        coordinator._warn_unknown_hardware("NO_BATTERY", None, [], None, "option")
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1
    assert "GEN3/SINGLE" in warnings[0].getMessage()
    with caplog.at_level("WARNING"):
        coordinator._warn_unknown_hardware("BASE2_SINGLE", None, [], None, "option")
    assert len([r for r in caplog.records if r.levelname == "WARNING"]) == 2


def test_capacity_attributes_keep_the_raw_hardware():
    batteries = [{"generation": "GEN3", "variant": "SINGLE", "generation_code": 2, "variant_code": 1}]
    dashboard, _ = _capacity({"battery_capacity": "39.2 kWh (1 Core)"}, "SOMETHING_NEW", batteries)
    assert dashboard["hardware_sku"] == "SOMETHING_NEW"
    assert dashboard["batteries"] == batteries


def test_device_model_uses_the_sku_then_the_battery_model():
    from custom_components.base_power.entity import DEFAULT_MODEL, device_model

    assert device_model({"dashboard": {"hardware_sku": "GRO_DUAL"}}) == "GRO_DUAL"
    batteries = [{"generation": "GEN1", "variant": "SINGLE"}]
    assert device_model({"dashboard": {"hardware_sku": None, "batteries": batteries}}) == "GEN1 SINGLE"
    assert device_model({"dashboard": {"hardware_sku": "NO_BATTERY"}}) == DEFAULT_MODEL
    assert device_model(None) == DEFAULT_MODEL


# --- capacity for hardware the tables don't know -----------------------------------


def test_unknown_battery_uses_the_capacity_option():
    unknown = _models(("GEN4", "SINGLE"))
    dashboard, kwh = _capacity({"battery_capacity": "39.2 kWh (1 Core)"}, None, unknown)
    assert (kwh, dashboard["capacity_source"]) == (39.2, "option")
    assert "estimated_capacity_kwh" not in dashboard


def test_battery_type_sets_the_count_when_the_model_is_unknown():
    dashboard, kwh = _capacity({"battery_capacity": "25 kWh (1 unit)"}, None, _models(("GEN4", "DUAL")))
    assert (kwh, dashboard["battery_count"], dashboard["battery_count_source"]) == (25, 2, "battery_type")
    dashboard, _ = _capacity({}, None, _models(("GEN4", "DUAL")))
    assert dashboard["capacity_source"] == "default"


def test_dual_core_is_mapped_from_the_battery_model():
    dashboard, kwh = _capacity({"battery_capacity": "25 kWh (1 unit)"}, None, _models(("GEN3", "DUAL")))
    assert (kwh, dashboard["battery_count"], dashboard["capacity_source"]) == (78.4, 2, "model")


def test_base_nameplate_wins_over_the_option():
    home = {"product_name": "Base Core", "nameplate_capacity_kwh": 39.2}
    dashboard, kwh = _capacity({"battery_capacity": "25 kWh (1 unit)"}, None, [], home=home)
    assert (kwh, dashboard["battery_count"], dashboard["capacity_source"]) == (39.2, 1, "nameplate")
    assert dashboard["battery_count_source"] == "nameplate"
    assert dashboard["product_name"] == "Base Core"
    dashboard, kwh = _capacity({}, None, [], home={"nameplate_capacity_kwh": 78.4})
    assert (kwh, dashboard["battery_count"]) == (78.4, 2)
    # A known SKU still wins.
    dashboard, kwh = _capacity({}, "GRO_SINGLE", home=home)
    assert (kwh, dashboard["capacity_source"], dashboard["nameplate_capacity_kwh"]) == (25, "sku", 39.2)


def test_unknown_hardware_warning_names_the_source(caplog):
    coordinator_mod = _modules()[0]
    coordinator = coordinator_mod.BasePowerCoordinator.__new__(coordinator_mod.BasePowerCoordinator)
    gen3 = [{"generation": "GEN3", "variant": "SINGLE"}]
    with caplog.at_level("WARNING"):
        coordinator._warn_unknown_hardware(None, None, gen3, None, "nameplate")
        coordinator._warn_unknown_hardware(None, None, gen3, None, "nameplate")
        coordinator._warn_unknown_hardware(None, None, gen3, None, "option")
    messages = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert len(messages) == 2
    assert "the size Base reports" in messages[0]
    assert "Battery Capacity option" in messages[1]
