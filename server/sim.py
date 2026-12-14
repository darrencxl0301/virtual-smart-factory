"""Real-time simulation host: runs the plant in wall-clock time next to the Modbus slave and serves snapshots.

The HMI buttons are *field devices* (push-buttons wired to the PLC's inputs), so pressing one writes the plant's
operator-panel inputs, never the PLC. The PLC program decides what the line does about it.
"""
from __future__ import annotations

import threading
import time
from collections import deque

from bridge import tags as tagmod
from bridge.plc_link import PlcLink
from bridge.register_server import RegisterServer, RegisterTable
from plant.model import PlantConfig, PlantModel, build_feed

DT = 0.01                       # plant physics step, s
PULSE_S = 0.2                   # a momentary button is held this long (10 PLC scans at 20 ms)
STATES = ("IDLE", "RUN", "FAULT", "ESTOP")
BUTTONS = {"start": "start_pb", "reset": "reset_pb", "stop": "stop_nc"}   # stop is normally-closed
ENDLESS_REFILL = 20


class Simulation:
    def __init__(self, tags: tagmod.TagMap | None = None, serve_modbus: bool = True, port: int | None = None) -> None:
        self.tags = tags or tagmod.load()
        self.table = RegisterTable()
        self.plant = PlantModel()
        self.link = PlcLink(self.table, self.plant, self.tags)
        self.server = RegisterServer(self.table, port=port or self.tags.port) if serve_modbus else None
        self.lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._pulses: dict[str, float] = {}            # button -> release deadline (perf_counter)
        self._next = time.perf_counter()
        self._lags: deque[tuple[float, float]] = deque()  # (wall time, lag s) over the last few seconds
        self.endless = False
        self._seed = 100
        self.ticks = 0
        self.scan_rate = 0.0
        self._scan_ref: tuple[float, int] = (time.perf_counter(), 0)
        self.phase = "no-plc"                          # shown in the HMI: what the PLC side is doing
        self.phase_detail = ""
        self.link.exchange()

    # ---- lifecycle -----------------------------------------------------------------------------
    def start(self) -> None:
        if self.server:
            self.server.start()
        self._next = time.perf_counter()
        self._thread = threading.Thread(target=self._run, name="plant-loop", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(2)
        if self.server:
            self.server.stop()

    def _run(self) -> None:
        while not self._stop.is_set():
            now = time.perf_counter()
            if now - self._next > 0.5:                 # never replay a long stall as a burst of physics
                self._next = now
            with self.lock:
                while self._next <= now:
                    self._tick()
                    self._next += DT
                self._lags.append((time.time(), now - self._next + DT))
            self._stop.wait(0.002)

    def _tick(self) -> None:
        p = self.plant
        t = time.perf_counter()
        for name, deadline in list(self._pulses.items()):
            if t >= deadline:
                self._set_button(name, released=True)
                del self._pulses[name]
        if self.endless and p.feed_enabled and len(p.feed) < 5:
            self._seed += 1
            p.feed.extend(build_feed(ENDLESS_REFILL, self._seed))
        p.step(DT)
        self.link.exchange()
        self.ticks += 1
        if t - self._scan_ref[0] >= 1.0:
            scans = p.plc_status["scan_count"]
            self.scan_rate = ((scans - self._scan_ref[1]) & 0xFFFF) / (t - self._scan_ref[0])
            self._scan_ref = (t, scans)

    # ---- operator commands ---------------------------------------------------------------------
    def _set_button(self, name: str, released: bool) -> None:
        attr = BUTTONS[name]
        if name == "stop":                              # NC contact: pressed = open = False
            setattr(self.plant, attr, released)
        else:
            setattr(self.plant, attr, not released)

    def press(self, name: str) -> None:
        if name not in BUTTONS:
            raise ValueError(f"unknown button {name!r}")
        with self.lock:
            self._set_button(name, released=False)
            self._pulses[name] = time.perf_counter() + PULSE_S

    def estop(self, engaged: bool) -> None:
        """Latching mushroom button, wired normally-closed: engaged = contact open = estop_nc False."""
        with self.lock:
            self.plant.estop_nc = not engaged

    def infeed(self, on: bool) -> None:
        with self.lock:
            self.plant.feed_enabled = bool(on)

    def set_endless(self, on: bool) -> None:
        with self.lock:
            self.endless = bool(on)

    def reload(self, n: int = 30, seed: int = 42) -> None:
        """Clear the belt and bins and queue a fresh batch (the PLC keeps its own counters)."""
        n = max(1, min(int(n), 500))
        with self.lock:
            p = self.plant
            p.items.clear()
            p.feed.clear()
            p.spawned.clear()
            for c in p.bins.values():
                c.clear()
            p.feed.extend(build_feed(n, int(seed)))
            p._since_spawn = 1e9

    # ---- observation ---------------------------------------------------------------------------
    def lag_ms(self) -> float:
        horizon = time.time() - 5.0
        while self._lags and self._lags[0][0] < horizon:
            self._lags.popleft()
        return round(max((lag for _, lag in self._lags), default=0.0) * 1000, 1)

    def config(self) -> dict:
        c = self.plant.cfg
        return {"belt_length": c.belt_length, "item_len": c.item_len, "pe_x": c.pe_x, "div_b_x": c.div_b_x,
                "div_rej_x": c.div_rej_x, "div_window": c.div_window, "kinds": ["A", "B", "DEFECT"],
                "tags": [{"name": t.name, "iec": t.iec, "area": t.area, "dir": t.direction} for t in self.tags.tags]}

    def snapshot(self) -> dict:
        with self.lock:
            p = self.plant
            out = p.io_out()
            io = {t.name: (out[t.name] if t.direction == "plant_to_plc" else (p.cmd[t.name] if t.name in p.cmd
                                                                             else p.plc_status[t.name]))
                  for t in self.tags.tags}
            io = {k: (int(v) if isinstance(v, bool) else v) for k, v in io.items()}
            state = p.plc_status["state_word"]
            return {
                "t": round(p.t, 3),
                "wall": time.time(),
                "plc": {"state": STATES[state] if 0 <= state < len(STATES) else f"?{state}", **p.plc_status,
                        "master_connected": bool(self.server and self.server.active > 0
                                         and time.monotonic() - self.server.last_request < 1.0),
                        "scan_rate": round(self.scan_rate, 1), "phase": self.phase, "detail": self.phase_detail},
                "belt": {"speed": round(p.speed, 4), "travel_mm": round(p.travel_mm, 1)},
                "items": [{"id": i.id, "kind": i.kind, "x": round(i.pos - p.cfg.item_len / 2, 4)} for i in p.items],
                "arms": {"b": round(p.arm_b, 3), "rej": round(p.arm_rej, 3)},
                "lamps": {"run": bool(p.cmd["lamp_run"]), "fault": bool(p.cmd["lamp_fault"]),
                          "estop": bool(p.cmd["lamp_estop"])},
                "panel": {"stop_nc": p.stop_nc, "estop_nc": p.estop_nc, "start": p.start_pb, "reset": p.reset_pb},
                "bins": {b: dict(c) for b, c in p.bins.items()},
                "feed": {"remaining": len(p.feed), "spawned": len(p.spawned), "on": p.feed_enabled,
                         "endless": self.endless, "on_belt": len(p.items),
                         "spawned_by_kind": {k: sum(1 for _, kk in p.spawned if kk == k) for k in ("A", "B", "DEFECT")}},
                "events": list(p.events)[-12:],
                "io": io,
                "diag": {"lag_ms": self.lag_ms(), "ticks": self.ticks},
            }
