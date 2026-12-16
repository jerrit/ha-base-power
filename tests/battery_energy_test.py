"""Battery charged and discharged totals, added up from live Battery Power."""

from __future__ import annotations

import pytest

from custom_components.base_power.battery_energy import BatteryEnergy

NOW = 1_800_000_000  # on an hour boundary
GAP = 630  # one missed 5-minute snapshot plus slack


def _run(readings, max_gap=GAP):
    energy = BatteryEnergy()
    for at, kw in readings:
        energy.add(at, kw, max_gap)
    return energy


def test_unknown_until_the_first_reading():
    energy = BatteryEnergy()
    assert energy.started is False
    assert energy.add(None, 1.0, GAP) is False
    assert energy.started is False
    assert energy.add(NOW, 0.0, GAP) is True
    assert energy.started is True
    assert (energy.discharged_kwh, energy.charged_kwh) == (0.0, 0.0)


def test_steady_discharge_for_an_hour():
    # 5 kW for an hour, read every minute: 5 kWh.
    energy = _run((NOW + 60 * i, 5.0) for i in range(61))
    assert energy.discharged_kwh == pytest.approx(5.0)
    assert energy.charged_kwh == 0.0


def test_charging_is_negative_power():
    energy = _run((NOW + 60 * i, -2.0) for i in range(31))
    assert energy.charged_kwh == pytest.approx(1.0)
    assert energy.discharged_kwh == 0.0


def test_a_ramp_uses_the_trapezoid():
    # 0 → 6 kW over 10 minutes is 0.5 kWh, not 0 or 1.
    energy = _run([(NOW, 0.0), (NOW + 600, 6.0)], max_gap=900)
    assert energy.discharged_kwh == pytest.approx(0.5)


def test_a_sign_change_is_split_at_zero():
    # +3 kW to -1 kW over 4 minutes crosses zero at 3 minutes.
    energy = _run([(NOW, 3.0), (NOW + 240, -1.0)], max_gap=300)
    assert energy.discharged_kwh == pytest.approx(3 / 2 * 180 / 3600)
    assert energy.charged_kwh == pytest.approx(1 / 2 * 60 / 3600)


def test_a_long_gap_adds_nothing():
    energy = _run([(NOW, 5.0), (NOW + 300, 5.0), (NOW + 3900, 5.0), (NOW + 4200, 5.0)])
    # Only the two 5-minute pairs count. The hour between them is skipped.
    assert energy.discharged_kwh == pytest.approx(2 * 5.0 / 12)
    assert energy.skipped_seconds == 3600
    assert energy.counted_seconds == 600


def test_five_minute_snapshots_for_an_hour():
    # Base's real cadence: a new snapshot every 300 s, with a little jitter.
    times = [NOW + 300 * i + (2 if i % 2 else -2) for i in range(13)]
    energy = _run((at, 4.0) for at in times)
    assert energy.discharged_kwh == pytest.approx(4.0 * (times[-1] - times[0]) / 3600)
    assert energy.skipped_seconds == 0


def test_one_missed_snapshot_still_counts():
    energy = _run([(NOW, 6.0), (NOW + 602, 6.0)])
    assert energy.discharged_kwh == pytest.approx(6.0 * 602 / 3600)


def test_two_missed_snapshots_are_a_gap():
    energy = _run([(NOW, 6.0), (NOW + 900, 6.0)])
    assert energy.discharged_kwh == 0.0
    assert energy.skipped_seconds == 900


def test_a_repeated_snapshot_is_not_counted_twice():
    energy = _run([(NOW, 4.0), (NOW + 60, 4.0), (NOW + 60, 4.0), (NOW + 120, 4.0)])
    assert energy.discharged_kwh == pytest.approx(4.0 * 120 / 3600)


def test_a_clock_going_back_is_ignored():
    energy = _run([(NOW, 4.0), (NOW + 60, 4.0), (NOW + 30, 9.0)])
    assert energy.last == (NOW + 60, 4.0)
    assert energy.discharged_kwh == pytest.approx(4.0 / 60)


def test_a_missing_reading_ends_the_run():
    energy = BatteryEnergy()
    energy.add(NOW, 5.0, GAP)
    energy.add(NOW + 60, None, GAP)
    energy.add(NOW + 120, 5.0, GAP)
    assert energy.discharged_kwh == 0.0
    energy.add(NOW + 180, 5.0, GAP)
    assert energy.discharged_kwh == pytest.approx(5.0 / 60)


def test_stop_ends_the_run():
    energy = BatteryEnergy()
    energy.add(NOW, 5.0, GAP)
    energy.stop()
    energy.add(NOW + 60, 5.0, GAP)
    assert energy.discharged_kwh == 0.0


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), True, "5"])
def test_bad_readings_are_ignored(bad):
    energy = _run([(NOW, 5.0), (NOW + 60, bad), (NOW + 120, 5.0)])
    assert energy.discharged_kwh == 0.0


def test_discharge_is_split_into_hours():
    # 6 kW from 00:59 to 01:01 puts 0.1 kWh in each hour.
    energy = _run([(NOW + 3540, 6.0), (NOW + 3660, 6.0)])
    assert energy.discharged_by_hour == {
        NOW: pytest.approx(0.1),
        NOW + 3600: pytest.approx(0.1),
    }
    assert energy.discharged_since(NOW + 3600) == pytest.approx(0.1)
    assert energy.discharged_since(NOW) == pytest.approx(0.2)


def test_old_hours_are_dropped():
    energy = _run([(NOW, 6.0), (NOW + 60, 6.0)])
    energy.add(NOW + 30 * 3600, 0.0, GAP)
    energy.add(NOW + 30 * 3600 + 60, 0.0, GAP)
    assert energy.discharged_by_hour == {}
    # The running total keeps it.
    assert energy.discharged_kwh == pytest.approx(0.1)


def test_store_round_trip():
    energy = _run([(NOW, 6.0), (NOW + 60, 6.0), (NOW + 120, -3.0)])
    restored = BatteryEnergy.from_dict(energy.as_dict())
    assert restored.discharged_kwh == energy.discharged_kwh
    assert restored.charged_kwh == energy.charged_kwh
    assert restored.last == energy.last
    assert restored.discharged_by_hour == energy.discharged_by_hour
    assert restored.since == energy.since
    # After a restart the gap rule decides whether the last reading still counts.
    restored.add(NOW + 3600, -3.0, GAP)
    assert restored.charged_kwh == energy.charged_kwh


@pytest.mark.parametrize("data", [None, "x", {"discharged_kwh": "lots"}, {"last": [1]}])
def test_bad_store_data_starts_fresh(data):
    energy = BatteryEnergy.from_dict(data)
    assert energy.discharged_kwh == 0.0
    assert energy.started is False


# A real grid support event, 2026-12-15, from Base's 5-minute snapshots on
# the development account: (minutes after 13:19 UTC, battery kW, house kW).
# The battery sent about 1 kW to the grid on top of the house load. Base's
# 24-hour mix reported 1.051 kWh of battery to home afterwards.
DEC_15_EVENT = [
    (0, -0.3, 1.8),
    (5, 2.7, 1.9),
    (10, 2.8, 1.9),
    (15, 2.8, 1.9),
    (20, 2.8, 1.8),
    (25, 2.8, 1.7),
    (30, 2.8, 1.6),
    (35, 2.8, 1.6),
    (40, -1.5, 1.7),
    (45, 0.0, 1.6),
]


def test_a_real_grid_support_event():
    energy = BatteryEnergy()
    for minutes, battery_kw, home_kw in DEC_15_EVENT:
        energy.add(NOW + 60 * minutes, battery_kw, GAP, home_kw)
    # Matches what the sensor showed on that install.
    assert energy.discharged_kwh == pytest.approx(1.573, abs=0.001)
    # The house share is within 2% of Base's own figure.
    assert energy.to_home_since(NOW) == pytest.approx(1.051, rel=0.02)
    assert energy.discharged_since(NOW) > energy.to_home_since(NOW)


def test_battery_to_home_is_capped_at_the_house_load():
    energy = _run([])
    energy.add(NOW, 5.0, GAP, 2.0)
    energy.add(NOW + 300, 5.0, GAP, 2.0)
    assert energy.to_home_since(NOW) == pytest.approx(2.0 * 300 / 3600)
    assert energy.discharged_kwh == pytest.approx(5.0 * 300 / 3600)


def test_charging_supplies_nothing_to_the_house():
    energy = BatteryEnergy()
    energy.add(NOW, -2.0, GAP, 1.5)
    energy.add(NOW + 300, -2.0, GAP, 1.5)
    assert energy.to_home_since(NOW) == 0.0


def test_no_house_load_skips_only_the_house_share():
    energy = BatteryEnergy()
    energy.add(NOW, 3.0, GAP, None)
    energy.add(NOW + 300, 3.0, GAP, 1.0)
    energy.add(NOW + 600, 3.0, GAP, 1.0)
    assert energy.discharged_kwh == pytest.approx(3.0 * 600 / 3600)
    assert energy.to_home_since(NOW) == pytest.approx(1.0 * 300 / 3600)


def test_older_store_data_without_the_house_share_loads():
    energy = _run([(NOW, 6.0), (NOW + 300, 6.0)])
    data = energy.as_dict()
    del data["last_to_home"], data["to_home_by_hour"]
    restored = BatteryEnergy.from_dict(data)
    assert restored.discharged_kwh == energy.discharged_kwh
    assert restored.to_home_by_hour == {}
