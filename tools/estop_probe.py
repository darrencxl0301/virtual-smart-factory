#!/usr/bin/env python3
"""E-STOP while a diverter pulse is in progress, against the real PLC.

For each trial one type-B item travels to diverter B. When the item's centre reaches a chosen offset from the diverter
(negative = before it, positive = already past the fire point) this script presses E-STOP. Then the operator recovers
(release, RESET, START) and the item finishes its trip. The sweep covers E-STOP before the pulse starts, during it
(arm out, arm not yet out) and after it.

What must hold: an item is never lost silently. If it ends up anywhere but bin B, the PLC's `missed_divert` counter must
have gone up (the HMI raises an alarm from it). The converse may happen (counter up although the item was pushed in time:
the PLC only knows about the limit switch it managed to read) and is reported as an over-report.

Run:  python3 tools/estop_probe.py --runtime-dir ./openplc-runtime --strucpp-dir ./STruCpp
"""
from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))
from openplc_runtime import log  # noqa: E402
from p0_verify import git_rev  # noqa: E402
from server.managed import ManagedRuntime  # noqa: E402
from server.sim import Simulation  # noqa: E402


def wait_until(pred, timeout: float, step: float = 0.02):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if pred():
            return True
        time.sleep(step)
    return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--runtime-dir", type=Path, required=True)
    ap.add_argument("--strucpp-dir", type=Path, required=True)
    ap.add_argument("--offsets-mm", default="-90,-70,-50,-40,-30,-20,-10,0,10,20,30", help="E-STOP when the item centre is this far past diverter B")
    ap.add_argument("--reps", type=int, default=2)
    ap.add_argument("--evidence", type=Path, default=None)
    a = ap.parse_args()
    offsets = [int(x) for x in a.offsets_mm.split(",")]

    sim = Simulation()
    sim.start()
    mr = ManagedRuntime(sim, a.runtime_dir, a.strucpp_dir)
    trials: list[dict] = []
    try:
        mr.start()
        t0 = time.time()
        while sim.phase != "running" or not sim.snapshot()["plc"]["master_connected"]:
            if sim.phase == "error" or time.time() - t0 > 600:
                log(f"FAIL: PLC not ready ({sim.phase_detail})")
                return 2
            time.sleep(0.5)
        state = lambda: sim.snapshot()["plc"]["state"]  # noqa: E731
        sim.press("reset"); wait_until(lambda: state() == "IDLE", 5)
        sim.press("start"); wait_until(lambda: state() == "RUN", 5)
        order = [d for _ in range(a.reps) for d in offsets]
        for n, offset in enumerate(order, 1):
            p = sim.plant
            with sim.lock:
                sim.reload(1, 1)
                p.feed.clear(); p.feed.append("B")
                p.feed_enabled = False
            fired = threading.Event()
            missed0 = p.plc_status["missed_divert"]

            def watch(offset=offset):
                target = p.cfg.div_b_x + offset / 1000.0
                while not fired.is_set():
                    items = list(p.items)
                    if items and p.arm_b is not None and (items[0].pos - p.cfg.item_len / 2) >= target:
                        sim.estop(True)
                        fired.set()
                        return
                    time.sleep(0.0005)
            th = threading.Thread(target=watch, daemon=True)
            th.start()
            sim.infeed(True)
            if not fired.wait(12):
                fired.set(); th.join(1)
                log(f"  trial {n:2d}/{len(order)}: item was pushed away before reaching {offset:+d} mm; no E-STOP pressed (skipped)")
                trials.append({"offset_mm": offset, "skipped": True})
                continue
            time.sleep(1.2)
            sim.estop(False)
            sim.press("reset"); wait_until(lambda: state() == "IDLE", 5)
            sim.press("start"); wait_until(lambda: state() == "RUN", 5)
            wait_until(lambda: sum(sum(c.values()) for c in p.bins.values()) >= 1, 15)
            time.sleep(0.3)
            where = next((b for b, c in p.bins.items() if sum(c.values())), None)
            flagged = (p.plc_status["missed_divert"] - missed0) & 0xFFFF
            t = {"offset_mm": offset, "bin": where, "pushed": where == "B", "plc_missed_delta": flagged}
            trials.append(t)
            log(f"  trial {n:2d}/{len(order)}: E-STOP with item centre {offset:+4d} mm from diverter B -> item in bin {where}, PLC missed_divert +{flagged}")
        trials_run = [t for t in trials if not t.get("skipped")]
        pushed = [t for t in trials_run if t["pushed"]]
        lost = [t for t in trials_run if not t["pushed"]]
        silent = [t for t in lost if t["plc_missed_delta"] == 0]
        over = [t for t in pushed if t["plc_missed_delta"] > 0]
        summary = {"trials": len(trials_run), "skipped": len(trials) - len(trials_run), "pushed_in_time": len(pushed), "not_pushed": len(lost),
                   "silent_losses": len(silent), "over_reports": len(over)}
        log(f"SUMMARY {summary}")
        result = {"summary": summary, "trials": trials, "runtime_commit": git_rev(a.runtime_dir),
                  "strucpp_commit": git_rev(a.strucpp_dir)}
        if a.evidence:
            a.evidence.write_text(json.dumps(result, indent=2))
        return 0 if not silent else 1
    finally:
        mr.stop()
        sim.stop()


if __name__ == "__main__":
    sys.exit(main())
