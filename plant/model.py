"""Physical model of the sorting line. Pure Python: no networking, no PLC knowledge.

Geometry (metres along the belt, x = 0 at the infeed). An item's `pos` is its LEADING edge; it occupies [pos - len, pos].

    infeed 0 ---- photo-eye 0.30 ---- diverter B 1.40 ---- reject diverter 1.90 ---- end 2.50
                  (+ type sensor)      pushes type B          pushes DEFECT         type A falls off

Items are never classified by physics: a diverter pushes whatever is in front of it while its arm is
extended, so a PLC mistake shows up as a mis-sorted item in the bins.
"""
from __future__ import annotations

import random
from collections import Counter, deque
from dataclasses import dataclass, field

KINDS = ("A", "B", "DEFECT")
ENCODER_WRAP = 65536


@dataclass
class PlantConfig:
    belt_length: float = 2.5
    belt_speed: float = 0.5        # m/s at full speed
    slow_factor: float = 0.6       # belt_slow fault: a worn drive delivers this fraction of the commanded speed
    belt_accel: float = 2.0        # m/s^2
    item_len: float = 0.10
    pe_x: float = 0.30
    div_b_x: float = 1.40
    div_rej_x: float = 1.90
    div_window: float = 0.10       # arm reaches +/- this far around its x (measured from item centre)
    arm_time: float = 0.06         # s for an arm to extend or retract fully
    spawn_interval: float = 0.9    # s between infeed placements
    min_gap: float = 0.15          # clear belt required behind the previous item before placing a new one


@dataclass
class Item:
    id: int
    kind: str
    pos: float                     # leading edge, m


def build_feed(n: int = 100, seed: int = 42, share: tuple[float, float, float] = (0.5, 0.3, 0.2)) -> list[str]:
    """Exactly-proportioned, seeded, shuffled list of item kinds (so tests know the right answer)."""
    counts = [round(n * s) for s in share]
    counts[0] += n - sum(counts)
    kinds = [k for k, c in zip(KINDS, counts) for _ in range(c)]
    random.Random(seed).shuffle(kinds)
    return kinds


class PlantModel:
    def __init__(self, cfg: PlantConfig | None = None) -> None:
        self.cfg = cfg or PlantConfig()
        self.t = 0.0
        self.speed = 0.0
        self.travel_mm = 0.0
        self.items: list[Item] = []
        self.feed: deque[str] = deque()
        self.feed_enabled = False
        self._since_spawn = 1e9
        self._next_id = 1
        self.spawned: list[tuple[int, str]] = []          # ground truth (id, kind) in infeed order
        self.bins: dict[str, Counter] = {"A": Counter(), "B": Counter(), "REJ": Counter()}
        # operator panel (written by test harness / HMI)
        self.start_pb = False
        self.stop_nc = True
        self.estop_nc = True
        self.reset_pb = False
        # PLC command image (written by PlcLink)
        self.cmd: dict[str, int | bool] = {"conv_run": False, "divert_b": False, "divert_rej": False,
                                           "lamp_run": False, "lamp_fault": False, "lamp_estop": False}
        self.plc_status: dict[str, int] = {"state_word": 0, "scan_count": 0, "total_in": 0, "cmd_b": 0, "cmd_rej": 0,
                                           "missed_divert": 0, "fault_code": 0}
        # injected field faults (test bench); physics honours them, the PLC has to cope
        self.faults: dict[str, bool] = {"pe_blocked": False, "belt_stall": False, "belt_slow": False}
        self.heartbeat = 0
        self.arm_b = 0.0
        self.arm_rej = 0.0
        # what happened to each item that left the belt (for viewers; physics never reads this)
        self.events: deque[dict] = deque(maxlen=64)
        self._event_seq = 0

    # ---- helpers ---------------------------------------------------------------------------------
    def _centre(self, it: Item) -> float:
        return it.pos - self.cfg.item_len / 2

    @property
    def encoder(self) -> int:
        return int(self.travel_mm) % ENCODER_WRAP

    def _under_pe(self) -> Item | None:
        for it in self.items:
            if it.pos >= self.cfg.pe_x and it.pos - self.cfg.item_len <= self.cfg.pe_x:
                return it
        return None

    def _leave(self, it: Item, bin_name: str) -> None:
        self.bins[bin_name][it.kind] += 1
        self.items.remove(it)
        self._event_seq += 1
        self.events.append({"seq": self._event_seq, "id": it.id, "kind": it.kind, "bin": bin_name,
                            "x": round(self._centre(it), 4), "t": round(self.t, 3)})

    # ---- I/O images ------------------------------------------------------------------------------
    def io_out(self) -> dict[str, int | bool]:
        """Everything the plant presents to the PLC (field sensors + operator panel)."""
        it = self._under_pe()
        return {
            "start_pb": self.start_pb, "stop_nc": self.stop_nc, "estop_nc": self.estop_nc, "reset_pb": self.reset_pb,
            "pe_entry": it is not None or self.faults["pe_blocked"],        # a stuck-on sensor reads blocked
            "type_b": it is not None and it.kind == "B",
            "type_defect": it is not None and it.kind == "DEFECT",
            "encoder": self.encoder,
            "heartbeat": self.heartbeat,
            "arm_b_ext": int(self.arm_b >= 0.99),
            "arm_rej_ext": int(self.arm_rej >= 0.99),
        }

    def io_in(self, values: dict[str, int | bool]) -> None:
        """Apply what the PLC wrote (actuator commands and status words)."""
        for k, v in values.items():
            if k in self.cmd:
                self.cmd[k] = bool(v)
            elif k in self.plc_status:
                self.plc_status[k] = int(v)

    # ---- dynamics --------------------------------------------------------------------------------
    def step(self, dt: float) -> None:
        c = self.cfg
        self.t += dt
        self.heartbeat = (self.heartbeat + 1) % ENCODER_WRAP
        # belt drive: first-order acceleration limit; a jammed motor does not move whatever the PLC commands
        target = (c.belt_speed * (c.slow_factor if self.faults["belt_slow"] else 1.0)) if self.cmd["conv_run"] else 0.0
        dv = c.belt_accel * dt
        self.speed += max(-dv, min(dv, target - self.speed))
        if self.faults["belt_stall"]:
            self.speed = 0.0
        dx = self.speed * dt
        self.travel_mm += dx * 1000.0
        for it in self.items:
            it.pos += dx
        # diverter arms
        rate = dt / c.arm_time
        self.arm_b = min(1.0, self.arm_b + rate) if self.cmd["divert_b"] else max(0.0, self.arm_b - rate)
        self.arm_rej = min(1.0, self.arm_rej + rate) if self.cmd["divert_rej"] else max(0.0, self.arm_rej - rate)
        # arms push whatever is in reach (no classification in physics)
        for arm, x, name in ((self.arm_b, c.div_b_x, "B"), (self.arm_rej, c.div_rej_x, "REJ")):
            if arm >= 0.99:
                for it in list(self.items):
                    if abs(self._centre(it) - x) <= c.div_window:
                        self._leave(it, name)
        # items leaving the end of the belt drop into bin A
        for it in list(self.items):
            if it.pos - c.item_len >= c.belt_length:
                self._leave(it, "A")
        # infeed
        self._since_spawn += dt
        if self.feed_enabled and self.feed and self._since_spawn >= c.spawn_interval:
            clear = all(it.pos - c.item_len >= c.item_len + c.min_gap for it in self.items)
            if clear:
                kind = self.feed.popleft()
                self.items.append(Item(self._next_id, kind, c.item_len))
                self.spawned.append((self._next_id, kind))
                self._next_id += 1
                self._since_spawn = 0.0

    # ---- results ---------------------------------------------------------------------------------
    @property
    def finished(self) -> bool:
        return not self.feed and not self.items

    def expected_bins(self) -> dict[str, Counter]:
        n = Counter(k for _, k in self.spawned)
        return {"A": Counter({"A": n["A"]} if n["A"] else {}), "B": Counter({"B": n["B"]} if n["B"] else {}),
                "REJ": Counter({"DEFECT": n["DEFECT"]} if n["DEFECT"] else {})}

    def sorting_correct(self) -> bool:
        return self.finished and self.bins == self.expected_bins()
