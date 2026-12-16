"""Battery charged and discharged energy, added up from live Battery Power.

Base reports battery energy only as a rolling 24-hour total, which cannot
be split by day, and has no charged energy at all. Live Battery Power
(the snapshot's from_storage flow, positive discharging, negative charging)
is the only battery figure that changes over time, so these totals are
built from it.

Base refreshes the snapshot every 5 minutes, so that is the resolution.
Each pair of readings adds the area under a straight line between them
(the trapezoid rule, as Home Assistant's Integral helper does). When the
sign changes between two readings, the line is split where it crosses
zero, so a charge never counts as a discharge.

A gap longer than ``max_gap`` (one missed snapshot) adds nothing. Guessing what happened during
a missed poll or with polling turned off would give a confident wrong
number. Base's observed_at is the clock, so a snapshot Base has not
refreshed is not counted twice.

Discharged counts everything out of the battery, including what goes to
the grid during a grid support event. Base's own 24-hour figure counts only
what the battery supplied to the house. For diagnostics, the house share is
kept too: the discharge capped at the house's non-solar load at each reading.
"""

from __future__ import annotations

import math
from typing import Any

_HOUR = 3600
# Hourly discharge kept for the 24-hour check against Base's energy mix
_KEEP_HOURS = 26


class BatteryEnergy:
    """Running charged and discharged kWh that never go down."""

    def __init__(self) -> None:
        self.discharged_kwh = 0.0
        self.charged_kwh = 0.0
        # The last reading: (observed_at, kW). None after a gap.
        self.last: tuple[float, float] | None = None
        # Hour start (Unix seconds) → kWh discharged in that hour
        self.discharged_by_hour: dict[int, float] = {}
        # The battery's share of the house load at the last reading, in kW,
        # and hour start → kWh of it. Only for the check against Base.
        self.last_to_home: float | None = None
        self.to_home_by_hour: dict[int, float] = {}
        # Seconds counted, and seconds skipped as gaps, since counting began
        self.counted_seconds = 0.0
        self.skipped_seconds = 0.0
        # When counting began
        self.since: float | None = None

    @property
    def started(self) -> bool:
        """False until the first reading. The sensors stay unknown until then."""
        return self.since is not None

    def add(self, observed_at: Any, kw: Any, max_gap: float, home_kw: Any = None) -> bool:
        """Add the energy since the last reading. Returns True when something changed.

        ``home_kw`` is the house's non-solar load at the same reading, for
        the battery's share of it. A missing or non-finite reading ends the
        run, so the next good one starts fresh instead of bridging the hole.
        """
        if not _number(observed_at) or not _number(kw):
            self.stop()
            return False
        at, power = float(observed_at), float(kw)
        to_home = min(max(power, 0.0), max(float(home_kw), 0.0)) if _number(home_kw) else None
        changed = False
        if self.since is None:
            self.since = at
            changed = True
        previous = self.last
        if previous is not None and at <= previous[0]:
            # Base has not refreshed the snapshot, or the clock went back.
            return changed
        to_home_before = self.last_to_home
        self.last = (at, power)
        self.last_to_home = to_home
        if previous is None:
            return True
        start, before = previous
        gap = at - start
        if gap > max_gap:
            self.skipped_seconds += gap
            return True
        self.counted_seconds += gap
        discharged, charged = _split(before, power, gap)
        if discharged:
            self.discharged_kwh += discharged
            _add_hours(self.discharged_by_hour, start, gap, before, power)
        if to_home_before is not None and to_home is not None:
            _add_hours(self.to_home_by_hour, start, gap, to_home_before, to_home)
        self.charged_kwh += charged
        self._prune(at)
        return True

    def stop(self) -> None:
        """End the run, so the next reading does not bridge the time between."""
        self.last = None
        self.last_to_home = None

    def discharged_since(self, moment: float) -> float:
        """kWh discharged in the hours that began at or after ``moment``."""
        return sum(kwh for start, kwh in self.discharged_by_hour.items() if start >= moment)

    def to_home_since(self, moment: float) -> float:
        """kWh of house load the battery supplied in the hours from ``moment``."""
        return sum(kwh for start, kwh in self.to_home_by_hour.items() if start >= moment)

    def _prune(self, now: float) -> None:
        cutoff = now - _KEEP_HOURS * _HOUR
        for buckets in (self.discharged_by_hour, self.to_home_by_hour):
            for hour in [hour for hour in buckets if hour < cutoff]:
                del buckets[hour]

    def as_dict(self) -> dict[str, Any]:
        """Data for the store. The last reading is kept, and the gap rule
        decides after a restart whether it still counts."""
        return {
            "discharged_kwh": self.discharged_kwh,
            "charged_kwh": self.charged_kwh,
            "last": list(self.last) if self.last is not None else None,
            "discharged_by_hour": [[hour, kwh] for hour, kwh in self.discharged_by_hour.items()],
            "last_to_home": self.last_to_home,
            "to_home_by_hour": [[hour, kwh] for hour, kwh in self.to_home_by_hour.items()],
            "counted_seconds": self.counted_seconds,
            "skipped_seconds": self.skipped_seconds,
            "since": self.since,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> BatteryEnergy:
        """Rebuild from the store. Bad or missing data starts fresh."""
        energy = cls()
        if not isinstance(data, dict):
            return energy
        try:
            energy.discharged_kwh = max(float(data.get("discharged_kwh") or 0.0), 0.0)
            energy.charged_kwh = max(float(data.get("charged_kwh") or 0.0), 0.0)
            last = data.get("last")
            energy.last = (float(last[0]), float(last[1])) if last else None
            energy.discharged_by_hour = {
                int(hour): float(kwh) for hour, kwh in data.get("discharged_by_hour") or []
            }
            last_to_home = data.get("last_to_home")
            energy.last_to_home = float(last_to_home) if last_to_home is not None else None
            energy.to_home_by_hour = {
                int(hour): float(kwh) for hour, kwh in data.get("to_home_by_hour") or []
            }
            energy.counted_seconds = float(data.get("counted_seconds") or 0.0)
            energy.skipped_seconds = float(data.get("skipped_seconds") or 0.0)
            since = data.get("since")
            energy.since = float(since) if since is not None else None
        except (TypeError, ValueError, IndexError):
            return cls()
        return energy


def _number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _add_hours(
    buckets: dict[int, float], start: float, gap: float, before: float, after: float
) -> None:
    """Put the positive part of a straight line into hourly buckets."""
    moment = start
    end = start + gap
    while moment < end:
        hour = int(moment // _HOUR * _HOUR)
        piece_end = min(end, hour + _HOUR)
        p0 = before + (after - before) * (moment - start) / gap
        p1 = before + (after - before) * (piece_end - start) / gap
        positive, _ = _split(p0, p1, piece_end - moment)
        if positive:
            buckets[hour] = buckets.get(hour, 0.0) + positive
        moment = piece_end


def _split(before: float, after: float, seconds: float) -> tuple[float, float]:
    """(discharged kWh, charged kWh) for a straight line from before to after kW."""
    hours = seconds / _HOUR
    if before >= 0 and after >= 0:
        return (before + after) / 2 * hours, 0.0
    if before <= 0 and after <= 0:
        return 0.0, -(before + after) / 2 * hours
    # The sign changes: split where the line crosses zero.
    crossing = before / (before - after)
    first = before / 2 * hours * crossing
    second = after / 2 * hours * (1 - crossing)
    if before > 0:
        return first, -second
    return second, -first
