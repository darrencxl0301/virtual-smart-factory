"""Operator-facing supervision derived from the plant and PLC status: an alarm board and OEE.

Nothing here controls the line. Alarms follow the usual shape: a condition raises an alarm, it stays listed until the
condition is gone AND an operator has acknowledged it.

OEE (per production run, reset by "Load batch"):
  planned time   = simulation time since the line first ran, while there is work (items queued with the infeed on, or on the belt)
  Availability   = time the PLC was in RUN (with work) / planned time
  Performance    = items completed x rated cycle / RUN time, capped at 1   (rated cycle = the infeed interval, 0.9 s)
  Quality        = items of type A in bin A or type B in bin B / items completed (rejected defects count as not good)
  OEE            = Availability x Performance x Quality
"""
from __future__ import annotations

import itertools
import time
from collections import deque

ALARM_DEFS = {
    "estop": ("high", "E-STOP active"),
    "fault_jam": ("high", "FAULT: photo-eye blocked too long (jam)"),
    "fault_stall": ("high", "FAULT: belt stalled (commanded to run, encoder not moving)"),
    "fault_comms": ("high", "FAULT: plant link lost (heartbeat stopped)"),
    "link_lost": ("high", "PLC link lost: no Modbus traffic, drive watchdog tripped"),
    "missed_divert": ("medium", "Diverter pulse cut by E-stop: an item may be in the wrong bin"),
    "anomaly_speed": ("medium", "ANOMALY: belt speed far from its learned baseline (the PLC sees no fault)"),
    "anomaly_scan": ("medium", "ANOMALY: PLC scan rate far from its learned baseline"),
    "anomaly_faults": ("medium", "ANOMALY: repeated faults (3 or more in 5 minutes)"),
}
FAULT_KEYS = {1: "fault_jam", 2: "fault_stall", 3: "fault_comms"}


class AlarmBoard:
    def __init__(self) -> None:
        self._ids = itertools.count(1)
        self.live: dict[int, dict] = {}                  # id -> alarm (not yet cleared-and-acknowledged)
        self.history: deque[dict] = deque(maxlen=40)
        self._missed_seen = 0

    def _raise(self, key: str, cleared: bool = False) -> dict:
        sev, text = ALARM_DEFS[key]
        now = time.time()
        a = {"id": next(self._ids), "key": key, "severity": sev, "text": text, "raised": now,
             "cleared": now if cleared else None, "acked": False, "count": 1}
        self.live[a["id"]] = a
        return a

    def evaluate(self, active: set[str], missed_total: int) -> None:
        now = time.time()
        by_key = {a["key"]: a for a in self.live.values() if a["cleared"] is None}
        for key in active:
            if key not in by_key:
                self._raise(key)
        for key, a in by_key.items():
            if key not in active:
                a["cleared"] = now
        # event alarm: every increase of the PLC's missed-divert counter
        delta = (missed_total - self._missed_seen) & 0xFFFF
        if delta and delta < 0x8000:
            open_ev = next((a for a in self.live.values() if a["key"] == "missed_divert" and not a["acked"]), None)
            if open_ev:
                open_ev["count"] += delta
            else:
                self._raise("missed_divert", cleared=True)["count"] = delta
        self._missed_seen = missed_total
        for a in [a for a in self.live.values() if a["cleared"] is not None and a["acked"]]:
            self.history.append(self.live.pop(a["id"]))

    def ack(self, alarm_id: int | None = None) -> None:
        for a in self.live.values():
            if alarm_id is None or a["id"] == alarm_id:
                a["acked"] = True
        for a in [a for a in self.live.values() if a["cleared"] is not None and a["acked"]]:
            self.history.append(self.live.pop(a["id"]))

    def snapshot(self) -> list[dict]:
        rows = sorted(self.live.values(), key=lambda a: (a["cleared"] is not None, -a["raised"]))
        return [{**a, "active": a["cleared"] is None} for a in rows][:20]


class Oee:
    def __init__(self, rated_cycle_s: float) -> None:
        self.rated = rated_cycle_s
        self.reset()

    def reset(self) -> None:
        self.started = False
        self.planned_s = 0.0
        self.run_s = 0.0

    def update(self, dt: float, running: bool, work: bool) -> None:
        if running and work:
            self.started = True
        if self.started and work:
            self.planned_s += dt
            if running:
                self.run_s += dt

    def snapshot(self, bins: dict) -> dict:
        total = sum(sum(c.values()) for c in bins.values())
        good = bins["A"].get("A", 0) + bins["B"].get("B", 0)
        a = self.run_s / self.planned_s if self.planned_s > 0 else None
        p = min(1.0, total * self.rated / self.run_s) if self.run_s > 0 else None
        q = good / total if total > 0 else None
        oee = a * p * q if None not in (a, p, q) else None
        r = lambda v: None if v is None else round(v, 4)  # noqa: E731
        return {"availability": r(a), "performance": r(p), "quality": r(q), "oee": r(oee), "good": good, "total": total,
                "run_s": round(self.run_s, 1), "planned_s": round(self.planned_s, 1), "rated_cycle_s": self.rated}
