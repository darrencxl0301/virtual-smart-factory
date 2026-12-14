"""Anomaly detection on the telemetry stream: small, explainable, no ML library.

Two statistical detectors learn what "normal" looks like from the line itself, one rule watches for a pattern.

* ``ZDetector``: collects a window of samples, takes its mean and scores it against a baseline learned from the first
  few windows (median and MAD, the robust version of mean and standard deviation). A deviation of ``z_on`` robust
  sigmas for ``confirm`` windows in a row raises the anomaly; it clears below ``z_off`` for ``confirm`` windows.
  The sigma has a floor (a few percent of the median) because a simulated line is almost noise-free and a MAD of zero
  would turn every tiny change into an infinite z-score.
* ``RepeatedFaults``: a rule, not statistics: N entries into FAULT within a time window (an intermittent fault that
  the PLC keeps clearing and the operator keeps resetting).

What the statistics add over the PLC's own supervision: the PLC trips on hard limits (jam 800 ms, stall 1.5 s, link
500 ms). A drive that is merely slow keeps the PLC happy, the encoder moves, nothing faults, but throughput quietly drops.

Limits, on purpose: the baseline is learned once from healthy operation and then frozen (call ``reset`` to re-learn), it
assumes the line was healthy while learning, and it has only been exercised on simulated data.
"""
from __future__ import annotations

import statistics
from collections import deque

RUN_SETTLE_S = 2.0              # ignore the belt this long after the conveyor starts (acceleration, items bunching)


class RobustBaseline:
    """Median / MAD baseline learned from the first ``n_cal`` observations, then frozen."""

    def __init__(self, n_cal: int, rel_floor: float, abs_floor: float = 0.0) -> None:
        self.n_cal, self.rel_floor, self.abs_floor = n_cal, rel_floor, abs_floor
        self.reset()

    def reset(self) -> None:
        self._cal: list[float] = []
        self.median: float | None = None
        self.sigma: float | None = None

    @property
    def calibrated(self) -> bool:
        return self.median is not None

    @property
    def progress(self) -> tuple[int, int]:
        return (self.n_cal if self.calibrated else len(self._cal), self.n_cal)

    def observe(self, x: float) -> float | None:
        """Learning: returns None. Learned: returns the robust z-score of x."""
        if self.median is None:
            self._cal.append(x)
            if len(self._cal) >= self.n_cal:
                med = statistics.median(self._cal)
                mad = statistics.median(abs(v - med) for v in self._cal)
                self.median = med
                self.sigma = max(1.4826 * mad, self.rel_floor * abs(med), self.abs_floor, 1e-9)
            return None
        return (x - self.median) / self.sigma


class ZDetector:
    def __init__(self, name: str, key: str, label: str, baseline: RobustBaseline, window: int,
                 z_on: float = 6.0, z_off: float = 3.0, confirm: int = 3, unit: str = "") -> None:
        self.name, self.key, self.label, self.unit = name, key, label, unit
        self.baseline, self.window, self.z_on, self.z_off, self.confirm = baseline, window, z_on, z_off, confirm
        self.reset()

    def reset(self) -> None:
        self.baseline.reset()
        self.buf: list[float] = []
        self.state = "learning"                     # learning -> normal <-> anomaly
        self.value: float | None = None
        self.z: float | None = None
        self._over = self._under = 0

    def gap(self) -> None:
        """The signal is not valid right now (belt stopped, link down): drop the half-filled window."""
        self.buf.clear()

    def feed(self, x: float, ts: float) -> dict | None:
        self.buf.append(x)
        if len(self.buf) < self.window:
            return None
        v = sum(self.buf) / len(self.buf)
        self.buf.clear()
        self.value = v
        z = self.baseline.observe(v)
        if z is None:
            self.state = "normal" if self.baseline.calibrated else "learning"
            return None
        self.z = z
        if self.state != "anomaly":
            self.state = "normal"
            self._over = self._over + 1 if abs(z) >= self.z_on else 0
            if self._over >= self.confirm:
                self.state, self._under = "anomaly", 0
                return self._event("raised", ts)
        else:
            self._under = self._under + 1 if abs(z) < self.z_off else 0
            if self._under >= self.confirm:
                self.state, self._over = "normal", 0
                return self._event("cleared", ts)
        return None

    def _event(self, what: str, ts: float) -> dict:
        return {"ts": ts, "detector": self.name, "key": self.key, "state": what, "label": self.label,
                "value": round(self.value, 4), "baseline": round(self.baseline.median, 4), "z": round(self.z, 1),
                "threshold": self.z_on, "unit": self.unit}

    def status(self) -> dict:
        done, need = self.baseline.progress
        return {"name": self.name, "label": self.label, "state": self.state, "unit": self.unit,
                "value": None if self.value is None else round(self.value, 4),
                "baseline": None if not self.baseline.calibrated else round(self.baseline.median, 4),
                "z": None if self.z is None else round(self.z, 1), "learned": done, "need": need, "kind": "statistical"}


class RepeatedFaults:
    """Rule: at least ``count`` entries into FAULT within ``window_s``."""

    key = "anomaly_faults"
    name = "repeated_faults"
    label = "Repeated faults"

    def __init__(self, count: int = 3, window_s: float = 300.0) -> None:
        self.count, self.window_s = count, window_s
        self.reset()

    def reset(self) -> None:
        self.entries: deque[float] = deque()
        self.active = False
        self._prev: str | None = None

    def feed(self, state: str, ts: float) -> dict | None:
        if state == "FAULT" and self._prev not in (None, "FAULT"):
            self.entries.append(ts)
        self._prev = state
        while self.entries and ts - self.entries[0] > self.window_s:
            self.entries.popleft()
        now_active = len(self.entries) >= self.count
        if now_active != self.active:
            self.active = now_active
            return {"ts": ts, "detector": self.name, "key": self.key, "state": "raised" if now_active else "cleared",
                    "label": self.label, "value": len(self.entries), "baseline": 0, "z": None,
                    "threshold": self.count, "unit": f"in {int(self.window_s)} s"}
        return None

    def status(self) -> dict:
        return {"name": self.name, "label": self.label, "state": "anomaly" if self.active else "normal", "unit": f"in {int(self.window_s)} s",
                "value": len(self.entries), "baseline": 0, "z": None, "learned": 1, "need": 1, "kind": "rule"}


class AnomalyEngine:
    """Feeds one telemetry sample at a time to the detectors."""

    def __init__(self, hz: float = 10.0) -> None:
        self.speed = ZDetector("belt_speed", "anomaly_speed", "Belt speed", RobustBaseline(n_cal=10, rel_floor=0.02),
                               window=int(2 * hz), unit="m/s")
        self.scan = ZDetector("scan_rate", "anomaly_scan", "PLC scan rate", RobustBaseline(n_cal=10, rel_floor=0.03),
                              window=int(3 * hz), confirm=5, unit="scans/s")
        self.faults = RepeatedFaults()
        self.detectors = (self.speed, self.scan, self.faults)
        self._run_since: float | None = None
        self.raised_total = 0

    def reset(self) -> None:
        for d in self.detectors:
            d.reset()
        self._run_since = None

    @property
    def active(self) -> frozenset:
        return frozenset(d.key for d in self.detectors if (d.state == "anomaly" if hasattr(d, "state") else d.active))

    def update(self, s: dict) -> list[dict]:
        ts, out = s["ts"], []
        live = bool(s["link_ok"])
        if live and s["state"] == "RUN" and s["conv_run"]:
            self._run_since = self._run_since if self._run_since is not None else ts
            if ts - self._run_since >= RUN_SETTLE_S:
                ev = self.speed.feed(float(s["belt_speed"]), ts)
                out.append(ev) if ev else None
            else:
                self.speed.gap()
        else:
            self._run_since = None
            self.speed.gap()
        if live and s["scan_rate"] > 0:
            ev = self.scan.feed(float(s["scan_rate"]), ts)
            out.append(ev) if ev else None
        else:
            self.scan.gap()
        ev = self.faults.feed(s["state"], ts) if live else None
        out.append(ev) if ev else None
        self.raised_total += sum(1 for e in out if e["state"] == "raised")
        return out

    def status(self) -> dict:
        return {"detectors": [d.status() for d in self.detectors], "active": sorted(self.active), "raised_total": self.raised_total}
