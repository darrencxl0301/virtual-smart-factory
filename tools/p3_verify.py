#!/usr/bin/env python3
"""P3 end-to-end verification: fault injection, alarms and OEE on the real OpenPLC, driven by clicks in headless Chrome.

Run:  python3 tools/p3_verify.py --runtime-dir ./openplc-runtime --strucpp-dir ./STruCpp
(needs `cd web && npm ci && npm run build`, `pip install playwright`, and a Chrome; see --chrome)

The three faults are injected on an empty belt on purpose: a blind or stuck entry sensor loses tracking of items that
pass while it is wrong, which is a different (and expected) failure from what is measured here. Tracking after recovery
is checked with a full batch at the end.
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
from openplc_runtime import log  # noqa: E402
from p0_verify import git_rev  # noqa: E402

PORT = 8766
BASE = f"http://127.0.0.1:{PORT}"
http = requests.Session()
http.trust_env = False


def state() -> dict:
    return http.get(f"{BASE}/api/state", timeout=5).json()


def wait_until(pred, timeout: float, step: float = 0.03):
    t0 = time.time()
    while time.time() - t0 < timeout:
        v = pred()
        if v:
            return v
        time.sleep(step)
    return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--runtime-dir", type=Path, required=True)
    ap.add_argument("--strucpp-dir", type=Path, required=True)
    ap.add_argument("--chrome", default=None)
    ap.add_argument("--batch", type=int, default=18)
    ap.add_argument("--evidence", type=Path, default=ROOT / "docs" / "p3-evidence.json")
    ap.add_argument("--shots", type=Path, default=ROOT / "docs" / "img")
    a = ap.parse_args()
    if not (ROOT / "web" / "dist" / "index.html").exists():
        raise SystemExit("web UI not built: cd web && npm ci && npm run build")
    from playwright.sync_api import sync_playwright

    a.shots.mkdir(parents=True, exist_ok=True)
    ev: dict = {"generated": time.strftime("%Y-%m-%d %H:%M:%S %Z"),
                "environment": {"runtime_commit": git_rev(a.runtime_dir), "strucpp_commit": git_rev(a.strucpp_dir),
                                "python": sys.version.split()[0]}}
    checks: list[dict] = []
    latencies: dict[str, float] = {}

    def check(name: str, passed: bool, detail: str = "") -> bool:
        checks.append({"name": name, "pass": bool(passed), "detail": detail})
        log(f"  {'PASS' if passed else 'FAIL'}  {name} {detail}")
        return bool(passed)

    srv_log = ROOT / "build" / "server-p3.log"
    srv_log.parent.mkdir(exist_ok=True)
    log(f"[1/6] start server with a managed OpenPLC on :{PORT}")
    proc = subprocess.Popen([sys.executable, "-m", "server", "--port", str(PORT), "--runtime-dir", str(a.runtime_dir),
                             "--strucpp-dir", str(a.strucpp_dir)], cwd=ROOT, stdout=open(srv_log, "ab"),
                            stderr=subprocess.STDOUT, start_new_session=True)
    ok = False
    try:
        t0 = time.time()
        while time.time() - t0 < 900:
            try:
                h = http.get(f"{BASE}/api/health", timeout=3).json()
            except requests.RequestException:
                h = {"phase": "server-starting", "master_connected": False}
            if h["phase"] == "error":
                log("FAIL: PLC start-up error: " + state()["plc"]["detail"])
                return 2
            if h["phase"] == "running" and h["master_connected"]:
                break
            time.sleep(1)
        else:
            log("FAIL: PLC never became ready")
            return 3
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=a.chrome, args=[
                "--no-sandbox", "--use-gl=angle", "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--ignore-gpu-blocklist"])
            ev["environment"]["browser"] = browser.version
            page = browser.new_page(viewport={"width": 1440, "height": 860})
            errors: list[str] = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
            page.goto(f"{BASE}/?fps=8")
            page.wait_for_selector("#b-ws.ok", timeout=15000)
            txt = lambda sel: page.inner_text(sel).strip()  # noqa: E731
            shot = lambda n: page.screenshot(path=str(a.shots / n))  # noqa: E731
            alarms_text = lambda: txt("#alarms")  # noqa: E731
            st = lambda: state()["plc"]["state"]  # noqa: E731

            def timed_fault(button: str, expect_code: int, label: str, timeout: float):
                t = time.time()
                page.click(button)
                got = wait_until(lambda: st() == "FAULT" and state()["plc"]["fault_code"] == expect_code, timeout, 0.02)
                latencies[label] = round(time.time() - t, 2) if got else None
                return got

            log("[2/6] operate: RESET, START (empty belt)")
            page.click("#btn-reset"); wait_until(lambda: st() == "IDLE", 5)
            page.click("#btn-start")
            check("line is RUNNING with the belt at full speed", bool(wait_until(lambda: st() == "RUN" and state()["belt"]["speed"] > 0.49, 5)))
            page.click("#btn-ack")
            time.sleep(0.3)

            log("[3/6] fault 1: photo-eye stuck blocked")
            check("click 'Photo-eye stuck' -> PLC goes to FAULT with code 1 (jam timer)", bool(timed_fault("#f-pe_blocked", 1, "pe_blocked_to_fault_s", 6)),
                  f"after {latencies.get('pe_blocked_to_fault_s')} s")
            check("belt stops, fault lamp on, hint names the cause, alarm listed",
                  wait_until(lambda: state()["belt"]["speed"] == 0, 3) is not None and state()["lamps"]["fault"]
                  and bool(wait_until(lambda: "Photo-eye" in txt("#hint") and "photo-eye blocked" in alarms_text().lower() and txt("#state") == "FAULT", 3)))
            shot("p3-hmi-fault.png")
            page.click("#f-pe_blocked")
            page.click("#btn-reset")
            check("fault removed + RESET -> IDLE; alarm stays listed (cleared, not acknowledged)",
                  bool(wait_until(lambda: st() == "IDLE", 4)) and "photo-eye blocked" in alarms_text().lower()
                  and any((not a_["active"]) and (not a_["acked"]) for a_ in state()["alarms"] if a_["key"] == "fault_jam"))
            page.click("#btn-ack")
            check("Acknowledge all -> cleared alarms disappear", bool(wait_until(lambda: "photo-eye" not in alarms_text().lower(), 3)))
            page.click("#btn-start")
            check("START -> RUN again after the jam", bool(wait_until(lambda: st() == "RUN", 4)))

            log("[4/6] fault 2: belt stall (motor jam)")
            check("click 'Belt stall' -> PLC FAULT code 2 (commanded to run, encoder not moving)", bool(timed_fault("#f-belt_stall", 2, "belt_stall_to_fault_s", 8)),
                  f"after {latencies.get('belt_stall_to_fault_s')} s")
            check("alarm 'belt stalled' listed and hint explains it",
                  bool(wait_until(lambda: "belt stalled" in alarms_text().lower() and "encoder" in txt("#hint").lower(), 3)))
            page.click("#f-belt_stall"); page.click("#btn-reset"); wait_until(lambda: st() == "IDLE", 4)
            page.click("#btn-ack"); page.click("#btn-start")
            check("belt runs again at full speed after the stall is cleared", bool(wait_until(lambda: st() == "RUN" and state()["belt"]["speed"] > 0.49, 6)))

            log("[5/6] fault 3: Modbus link loss")
            t = time.time()
            page.click("#f-comms_loss")
            stopped = wait_until(lambda: state()["belt"]["speed"] == 0.0, 4, 0.02)
            latencies["link_loss_to_belt_stopped_s"] = round(time.time() - t, 2) if stopped else None
            check("link loss: the plant's drive watchdog stops the belt without any PLC command", bool(stopped),
                  f"after {latencies['link_loss_to_belt_stopped_s']} s")
            check("HMI shows 'PLC link lost' (badge, alarm, hint) instead of a stale RUN",
                  bool(wait_until(lambda: "link lost" in alarms_text().lower() and "link lost" in txt("#hint").lower() and txt("#state") == "-", 4)))
            shot("p3-hmi-linkloss.png")
            time.sleep(1.0)
            t = time.time()
            page.click("#f-comms_loss")
            got = wait_until(lambda: st() == "FAULT" and state()["plc"]["fault_code"] == 3, 8, 0.02)
            latencies["link_back_to_fault3_s"] = round(time.time() - t, 2) if got else None
            check("link restored: the PLC itself noticed (heartbeat stale) and is in FAULT code 3", bool(got), f"{latencies['link_back_to_fault3_s']} s after restore")
            page.click("#btn-reset")
            check("RESET -> IDLE once the link is healthy", bool(wait_until(lambda: st() == "IDLE", 5)))
            page.click("#btn-start")
            check("START -> RUN", bool(wait_until(lambda: st() == "RUN", 4)))
            page.click("#btn-ack")
            check("no active alarm left after recovery",
                  bool(wait_until(lambda: not any(a_["active"] and a_["key"] != "estop" for a_ in state()["alarms"]), 3)))

            log(f"[6/6] recovery proof: a full batch of {a.batch} items, then OEE")
            page.fill("#in-n", str(a.batch)); page.fill("#in-seed", "5")
            page.click("#btn-reload")
            wait_until(lambda: state()["feed"]["remaining"] == a.batch, 3)
            page.click("#btn-infeed")
            done = wait_until(lambda: (lambda s: s["feed"]["remaining"] == 0 and s["feed"]["on_belt"] == 0 and s["feed"]["spawned"] == a.batch)(state()),
                              a.batch * 1.3 + 60, 0.25)
            time.sleep(1.5)
            s = state()
            truth = s["feed"]["spawned_by_kind"]
            want = {"A": {"A": truth["A"]} if truth["A"] else {}, "B": {"B": truth["B"]} if truth["B"] else {},
                    "REJ": {"DEFECT": truth["DEFECT"]} if truth["DEFECT"] else {}}
            check("batch completes and every item is in the right bin after all three faults", bool(done) and s["bins"] == want, f"bins={s['bins']} truth={truth}")
            check("PLC reports no missed diverts (no E-STOP happened during the batch)", s["plc"]["missed_divert"] == 0)
            o = s["oee"]
            good, total = truth["A"] + truth["B"], a.batch
            check("OEE: quality equals good/total from ground truth", o["total"] == total and o["good"] == good and abs(o["quality"] - good / total) < 1e-3,
                  f"Q={o['quality']} expected {good}/{total}")
            check("OEE: A, P in [0,1] and OEE = A x P x Q",
                  all(0 <= o[k] <= 1 for k in ("availability", "performance", "quality")) and abs(o["oee"] - o["availability"] * o["performance"] * o["quality"]) < 2e-3,
                  f"A={o['availability']} P={o['performance']} Q={o['quality']} OEE={o['oee']} (run {o['run_s']} s of {o['planned_s']} s)")
            check("HMI shows the same OEE numbers", txt("#o-oee") == f"{o['oee'] * 100:.1f} %" or abs(float(txt('#o-oee').split()[0]) - o["oee"] * 100) < 1.5,
                  f"HMI={txt('#o-oee')}")
            shot("p3-hmi-oee.png")
            check("no JavaScript errors in the browser console", not errors, "; ".join(errors[:3]))
            ev["oee"] = o
            ev["batch"] = {"items": a.batch, "truth": truth, "bins": s["bins"]}
            browser.close()
        ev["detection_latencies_s"] = latencies
        ev["note"] = "latencies include the headless-browser click and 50 ms API polling; PLC timers are 800 ms (jam), 1500 ms (stall), 500 ms (heartbeat)"
        ok = all(c["pass"] for c in checks)
    finally:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            proc.wait(30)
        except Exception:  # noqa: BLE001
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except Exception:  # noqa: BLE001
                pass
        ev["checks"], ev["all_passed"] = checks, ok
        a.evidence.parent.mkdir(parents=True, exist_ok=True)
        a.evidence.write_text(json.dumps(ev, indent=2))
        log(f"RESULT: {sum(c['pass'] for c in checks)}/{len(checks)} checks passed -> {a.evidence}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
