#!/usr/bin/env python3
"""P1 closed-loop verification: real OpenPLC Runtime v4 sorts 100 simulated items in real time.

    plant model (Python, 10 ms physics)  <-- register table / Modbus slave :5021 -->  OpenPLC (ST, 20 ms task)

Pass criteria: every item ends in the correct bin (A at belt end, B via diverter B, DEFECT via reject diverter),
zero mis-sorted items, PLC counters agree with ground truth, and no spurious FAULT/ESTOP.

Run:  python3 tools/p1_verify.py --runtime-dir ./openplc-runtime --strucpp-dir ./STruCpp
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))
from bridge import tags as tagmod  # noqa: E402
from bridge.plc_link import PlcLink  # noqa: E402
from bridge.register_server import RegisterServer, RegisterTable  # noqa: E402
from build_bundle import build  # noqa: E402
from openplc_runtime import TEST_CREDS, Runtime, log, wait_until  # noqa: E402
from p0_verify import git_rev  # noqa: E402
from plant.model import PlantModel, build_feed  # noqa: E402

DT = 0.01          # plant physics step
STATE = {"IDLE": 0, "RUN": 1, "FAULT": 2, "ESTOP": 3}


class RealtimePlant:
    """Steps the plant in wall-clock time (the PLC runs in wall-clock time) and syncs registers every step."""

    def __init__(self, plant: PlantModel, link: PlcLink):
        self.plant, self.link = plant, link
        self._next = time.perf_counter()
        self.max_lag = 0.0
        self.resyncs = 0
        self.states_seen: Counter = Counter()

    def resync(self) -> None:
        """Re-anchor the plant clock to now (used after long idle gaps such as runtime start-up/compile)."""
        self._next = time.perf_counter()
        self.max_lag = 0.0

    def pump(self, until=None, timeout: float = 5.0, progress=None) -> bool:
        t_end = time.perf_counter() + timeout
        last_report = 0.0
        while time.perf_counter() < t_end:
            now = time.perf_counter()
            if now - self._next > 0.5:      # never replay a long gap as a burst of physics steps
                self._next = now
                self.resyncs += 1
            self.max_lag = max(self.max_lag, now - self._next)
            while self._next <= now:
                self.plant.step(DT)
                self.link.exchange()
                self.states_seen[self.plant.plc_status["state_word"]] += 1
                self._next += DT
            if progress and now - last_report >= 10:
                progress()
                last_report = now
            if until and until():
                return True
            time.sleep(0.002)
        return bool(until and until())

    def pulse(self, name: str, ms: int = 150) -> None:
        setattr(self.plant, name, True)
        self.pump(timeout=ms / 1000)
        setattr(self.plant, name, False)
        self.pump(timeout=0.1)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--runtime-dir", type=Path, required=True)
    ap.add_argument("--strucpp-dir", type=Path, required=True)
    ap.add_argument("--items", type=int, default=100)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--evidence", type=Path, default=ROOT / "docs" / "p1-evidence.json")
    a = ap.parse_args()

    tm = tagmod.load()
    ev: dict = {"generated": time.strftime("%Y-%m-%d %H:%M:%S %Z"), "items": a.items, "seed": a.seed,
                "environment": {"runtime_version": (a.runtime_dir / "VERSION").read_text().strip(),
                                "runtime_commit": git_rev(a.runtime_dir), "strucpp_commit": git_rev(a.strucpp_dir),
                                "python": sys.version.split()[0], "host_cores": os.cpu_count()}}
    log("[1/5] generate master config from plc/tags.yaml and build bundle")
    conf = ROOT / "build" / "sorting_line.master.json"
    conf.parent.mkdir(exist_ok=True)
    conf.write_text(json.dumps(tagmod.master_config(tm), indent=2))
    ev["bundle"] = build(ROOT / "plc/sorting_line.st", conf, ROOT / "build/sorting_line.zip", a.strucpp_dir)

    table = RegisterTable()
    plant = PlantModel()
    plant.feed.extend(build_feed(a.items, a.seed))
    link = PlcLink(table, plant, tm)
    srv = RegisterServer(table, port=tm.port)
    link.exchange()
    srv.start()
    rt = Runtime(a.runtime_dir, ROOT / "build/runtime.log")
    sim = RealtimePlant(plant, link)
    ok, checks = False, []

    def check(name: str, passed: bool, detail: str = "") -> None:
        checks.append({"name": name, "pass": bool(passed), "detail": detail})
        log(f"  {'PASS' if passed else 'FAIL'}  {name} {detail}")

    try:
        log("[2/5] start runtime, upload, compile")
        rt.start()
        rt.login(*TEST_CREDS)
        st = rt.upload_and_wait(ROOT / "build/sorting_line.zip")
        ev["compile"] = {"status": st["status"], "exit_code": st.get("exit_code")}
        if st["status"] != "SUCCESS":
            log("compile FAILED:\n" + "\n".join(st.get("logs", [])[-25:]))
            return 2
        log("[3/5] start PLC, clear boot latch, start line")
        rt.start_plc()
        sim.resync()
        if not sim.pump(lambda: srv.connections > 0, timeout=8):
            log("FAIL: master never connected")
            return 3
        sim.pump(timeout=1.0)
        sim.pulse("reset_pb")
        check("boot: RESET -> IDLE", sim.pump(lambda: plant.plc_status["state_word"] == STATE["IDLE"], 2))
        sim.pulse("start_pb")
        check("START -> RUN", sim.pump(lambda: plant.plc_status["state_word"] == STATE["RUN"], 2))

        log(f"[4/5] sorting {a.items} items in real time (infeed every {plant.cfg.spawn_interval}s)")
        sim.states_seen.clear()
        sim.resync()
        plant.feed_enabled = True
        t0 = time.time()

        def progress():
            done = sum(sum(c.values()) for c in plant.bins.values())
            log(f"  progress: spawned {len(plant.spawned)}/{a.items}, sorted {done}, on belt {len(plant.items)}, "
                f"PLC state {plant.plc_status['state_word']}")

        finished = sim.pump(lambda: plant.finished, timeout=a.items * 1.2 + 60, progress=progress)
        sim.pump(timeout=0.5)
        elapsed = time.time() - t0
        n = Counter(k for _, k in plant.spawned)
        exp = plant.expected_bins()
        check("all items processed before timeout", finished, f"({elapsed:.0f}s)")
        check("bin A holds exactly the type-A items", plant.bins["A"] == exp["A"], f"{dict(plant.bins['A'])} vs {dict(exp['A'])}")
        check("bin B holds exactly the type-B items", plant.bins["B"] == exp["B"], f"{dict(plant.bins['B'])} vs {dict(exp['B'])}")
        check("reject bin holds exactly the DEFECT items", plant.bins["REJ"] == exp["REJ"], f"{dict(plant.bins['REJ'])} vs {dict(exp['REJ'])}")
        mis = sum(c for b, cnt in plant.bins.items() for k, c in cnt.items() if (b, k) not in {("A", "A"), ("B", "B"), ("REJ", "DEFECT")})
        check("zero mis-sorted items", mis == 0, f"misrouted={mis}")
        s = plant.plc_status
        check("PLC counters match ground truth", (s["total_in"], s["cmd_b"], s["cmd_rej"]) == (a.items, n["B"], n["DEFECT"]),
              f"PLC in/B/rej={s['total_in']}/{s['cmd_b']}/{s['cmd_rej']} truth={a.items}/{n['B']}/{n['DEFECT']}")
        check("no FAULT/ESTOP during the run", all(k in (0, 1) for k in sim.states_seen), f"states seen={dict(sim.states_seen)}")
        check("every item was handled exactly once", len(plant.spawned) == a.items and sum(sum(c.values()) for c in plant.bins.values()) == a.items)
        ev["result"] = {"elapsed_s": round(elapsed, 1), "truth": dict(n), "bins": {b: dict(c) for b, c in plant.bins.items()},
                        "plc": dict(plant.plc_status), "plant_max_step_lag_ms": round(sim.max_lag * 1000, 1),
                        "states_seen_during_sorting": dict(sim.states_seen)}
        log(f"  plant loop worst scheduling lag during sorting: {sim.max_lag * 1000:.1f} ms (clock resyncs: {sim.resyncs})")

        log("[5/5] fault path: stop the belt mid-run, resume, tracking must stay aligned")
        plant.bins = {"A": Counter(), "B": Counter(), "REJ": Counter()}
        plant.spawned.clear()
        plant.feed.extend(build_feed(20, a.seed + 1))
        sim.pump(lambda: len(plant.items) >= 3, timeout=15)
        plant.stop_nc = False
        sim.pump(timeout=2.0)                                   # belt stopped with items on it
        check("STOP halts the belt with items on it", plant.speed == 0 and len(plant.items) >= 1)
        plant.stop_nc = True
        sim.pulse("start_pb")
        finished2 = sim.pump(lambda: plant.finished, timeout=90)
        check("after stop/resume all items still sorted correctly", finished2 and plant.sorting_correct(),
              f"bins={ {b: dict(c) for b, c in plant.bins.items()} }")
        ok = all(c["pass"] for c in checks)
    finally:
        try:
            rt.stop_plc()
        except Exception:  # noqa: BLE001
            pass
        rt.stop()
        srv.stop()
        ev["checks"], ev["all_passed"] = checks, ok
        a.evidence.parent.mkdir(parents=True, exist_ok=True)
        a.evidence.write_text(json.dumps(ev, indent=2))
        log(f"RESULT: {sum(c['pass'] for c in checks)}/{len(checks)} checks passed -> {a.evidence}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
