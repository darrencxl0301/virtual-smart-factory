#!/usr/bin/env python3
"""Worst-case item pitch against the real PLC: items are placed as close together as the plant allows.

The normal infeed (0.9 s apart, 0.45 m pitch) is comfortable. After a STOP/START with the infeed left on, items bunch
up at the plant's minimum pitch (item length + min gap = 0.25 m). A diverter pulse that is too long then catches the
NEXT item, which is a real sorting error. This probe makes that situation the steady state so it is easy to repeat.

Run:  python3 tools/pitch_probe.py --runtime-dir ./openplc-runtime --strucpp-dir ./STruCpp [--st plc/sorting_line.st]
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))
from openplc_runtime import log  # noqa: E402
from p0_verify import git_rev  # noqa: E402
from plant.model import build_feed  # noqa: E402
from server.managed import ManagedRuntime  # noqa: E402
from server.sim import Simulation  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--runtime-dir", type=Path, required=True)
    ap.add_argument("--strucpp-dir", type=Path, required=True)
    ap.add_argument("--st", type=Path, default=ROOT / "plc" / "sorting_line.st")
    ap.add_argument("--items", type=int, default=60)
    ap.add_argument("--seed", type=int, default=3)
    ap.add_argument("--evidence", type=Path, default=None)
    a = ap.parse_args()

    sim = Simulation()
    sim.start()
    mr = ManagedRuntime(sim, a.runtime_dir, a.strucpp_dir, st=a.st)
    result: dict = {}
    try:
        mr.start()
        t0 = time.time()
        while sim.phase != "running" or not sim.snapshot()["plc"]["master_connected"]:
            if sim.phase == "error":
                log(f"FAIL: {sim.phase_detail}")
                return 2
            if time.time() - t0 > 600:
                log("FAIL: PLC never became ready")
                return 3
            time.sleep(0.5)
        log(f"PLC ready ({a.st.name}); RESET -> START")
        sim.press("reset"); time.sleep(0.6)
        sim.press("start"); time.sleep(0.6)
        assert sim.snapshot()["plc"]["state"] == "RUN", sim.snapshot()["plc"]
        with sim.lock:
            sim.plant.cfg.spawn_interval = 0.0            # place a new item whenever the infeed zone is clear: minimum pitch
            sim.plant.feed.extend(build_feed(a.items, a.seed))
            sim.plant.feed_enabled = True
        t0 = time.time()
        while True:
            s = sim.snapshot()
            if s["feed"]["remaining"] == 0 and s["feed"]["on_belt"] == 0:
                break
            if time.time() - t0 > a.items * 1.5 + 30:
                log("FAIL: timeout")
                return 4
            time.sleep(0.2)
        time.sleep(0.3)
        s = sim.snapshot()
        truth = s["feed"]["spawned_by_kind"]
        want = {"A": {"A": truth["A"]} if truth["A"] else {}, "B": {"B": truth["B"]} if truth["B"] else {},
                "REJ": {"DEFECT": truth["DEFECT"]} if truth["DEFECT"] else {}}
        ok_kind = {"A": "A", "B": "B", "REJ": "DEFECT"}
        mis = sum(n for b, kinds in s["bins"].items() for k, n in kinds.items() if k != ok_kind[b])
        pitch = sim.plant.cfg.item_len + sim.plant.cfg.min_gap
        log(f"items={a.items} truth={truth} bins={s['bins']} mis-sorted={mis} (pitch {pitch:.2f} m)")
        result = {"program": str(a.st.name), "items": a.items, "seed": a.seed, "pitch_m": round(pitch, 3), "truth": truth,
                  "bins": s["bins"], "mis_sorted": mis, "correct": s["bins"] == want, "plc": {k: s["plc"][k] for k in ("total_in", "cmd_b", "cmd_rej")},
                  "runtime_commit": git_rev(a.runtime_dir), "strucpp_commit": git_rev(a.strucpp_dir),
                  "sha_st_pulses": [ln.strip() for ln in a.st.read_text().splitlines() if "pulse_" in ln and "PT :=" in ln]}
        if a.evidence:
            a.evidence.write_text(json.dumps(result, indent=2))
        return 0 if result["correct"] else 1
    finally:
        mr.stop()
        sim.stop()


if __name__ == "__main__":
    sys.exit(main())
