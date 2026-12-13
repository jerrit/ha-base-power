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
        # Seconds counted, and seconds skipped as gaps, since counting began
        self.counted_seconds = 0.0
        self.skipped_seconds = 0.0
        # When counting began
        self.since: float | None = None

    @property
    def started(self) -> bool:
        """False until the first reading. The sensors stay unknown until then."""
        return self.since is not None

    def add(self, observed_at: Any, kw: Any, max_gap: float) -> bool:
        """Add the energy since the last reading. Returns True when something changed.

        A missing or non-finite reading ends the run, so the next good one
        starts fresh instead of bridging the hole.
        """
        if not _number(observed_at) or not _number(kw):
            self.last = None
            return False
        at, power = float(observed_at), float(kw)
        changed = False
        if self.since is None:
            self.since = at
            changed = True
        previous = self.last
        if previous is not None and at <= previous[0]:
            # Base has not refreshed the snapshot, or the clock went back.
            return changed
        self.last = (at, power)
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
            self._add_hour(start, gap, before, power)
        self.charged_kwh += charged
        self._prune(at)
        return True

    def stop(self) -> None:
        """End the run, so the next reading does not bridge the time between."""
        self.last = None

    def discharged_since(self, moment: float) -> float:
        """kWh discharged in the hours that began at or after ``moment``."""
        return sum(kwh for start, kwh in self.discharged_by_hour.items() if start >= moment)

    def _add_hour(self, start: float, gap: float, before: float, after: float) -> None:
        """Put the discharge into hourly buckets, split at each hour boundary."""
        moment = start
        end = start + gap
        while moment < end:
            hour = int(moment // _HOUR * _HOUR)
            piece_end = min(end, hour + _HOUR)
            p0 = before + (after - before) * (moment - start) / gap
            p1 = before + (after - before) * (piece_end - start) / gap
            discharged, _ = _split(p0, p1, piece_end - moment)
            if discharged:
                self.discharged_by_hour[hour] = self.discharged_by_hour.get(hour, 0.0) + discharged
            moment = piece_end

    def _prune(self, now: float) -> None:
        cutoff = now - _KEEP_HOURS * _HOUR
        for hour in [hour for hour in self.discharged_by_hour if hour < cutoff]:
            del self.discharged_by_hour[hour]

    def as_dict(self) -> dict[str, Any]:
        """Data for the store. The last reading is kept, and the gap rule
        decides after a restart whether it still counts."""
        return {
            "discharged_kwh": self.discharged_kwh,
            "charged_kwh": self.charged_kwh,
            "last": list(self.last) if self.last is not None else None,
            "discharged_by_hour": [[hour, kwh] for hour, kwh in self.discharged_by_hour.items()],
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
