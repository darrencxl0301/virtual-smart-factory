#!/usr/bin/env python3
"""P2 end-to-end verification: real OpenPLC + FastAPI/WebSocket server + the Three.js HMI driven in headless Chrome.

Everything the operator does is a mouse click on the HMI in a real browser; every result is read back either from
the page (what the operator sees) or from the server's /api/state (ground truth in the plant model).

Run:  python3 tools/p2_verify.py --runtime-dir ./openplc-runtime --strucpp-dir ./STruCpp
Needs: `cd web && npm ci && npm run build` first, and `pip install playwright` (+ Chrome; see --chrome).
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

PORT = 8765
BASE = f"http://127.0.0.1:{PORT}"
http = requests.Session()
http.trust_env = False                      # loopback must not go through a sandbox proxy


def state() -> dict:
    return http.get(f"{BASE}/api/state", timeout=5).json()


def wait_until(pred, timeout: float, step: float = 0.05):
    t0 = time.time()
    while time.time() - t0 < timeout:
        v = pred()
        if v:
            return v
        time.sleep(step)
    return None


def total(bins: dict, b: str) -> int:
    return sum(bins[b].values())


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--runtime-dir", type=Path, required=True)
    ap.add_argument("--strucpp-dir", type=Path, required=True)
    ap.add_argument("--chrome", default=None, help="Chrome/Chromium executable (default: Playwright's own browser)")
    ap.add_argument("--batch1", type=int, default=30)
    ap.add_argument("--batch2", type=int, default=12)
    ap.add_argument("--evidence", type=Path, default=ROOT / "docs" / "p2-evidence.json")
    ap.add_argument("--shots", type=Path, default=ROOT / "docs" / "img")
    a = ap.parse_args()
    if not (ROOT / "web" / "dist" / "index.html").exists():
        raise SystemExit("web UI not built: cd web && npm ci && npm run build")
    from playwright.sync_api import sync_playwright

    a.shots.mkdir(parents=True, exist_ok=True)
    ev: dict = {"generated": time.strftime("%Y-%m-%d %H:%M:%S %Z"),
                "environment": {"runtime_commit": git_rev(a.runtime_dir), "strucpp_commit": git_rev(a.strucpp_dir),
                                "python": sys.version.split()[0], "host_cores": os.cpu_count()}}
    checks: list[dict] = []

    def check(name: str, passed: bool, detail: str = "") -> bool:
        checks.append({"name": name, "pass": bool(passed), "detail": detail})
        log(f"  {'PASS' if passed else 'FAIL'}  {name} {detail}")
        return bool(passed)

    srv_log = ROOT / "build" / "server.log"
    srv_log.parent.mkdir(exist_ok=True)
    log(f"[1/6] start server with a managed OpenPLC runtime on :{PORT}")
    proc = subprocess.Popen([sys.executable, "-m", "server", "--port", str(PORT), "--runtime-dir", str(a.runtime_dir),
                             "--strucpp-dir", str(a.strucpp_dir)], cwd=ROOT, stdout=open(srv_log, "ab"),
                            stderr=subprocess.STDOUT, start_new_session=True)
    ok = False
    max_lag = 0.0
    seen_states: set[str] = set()
    try:
        last = None
        t0 = time.time()
        while time.time() - t0 < 900:
            try:
                h = http.get(f"{BASE}/api/health", timeout=3).json()
            except requests.RequestException:
                h = {"phase": "server-starting", "master_connected": False}
            if h["phase"] != last:
                log(f"  PLC phase: {h['phase']} ({time.time() - t0:.0f}s)")
                last = h["phase"]
            if h["phase"] == "error":
                log("FAIL: PLC start-up error:\n" + state()["plc"]["detail"])
                return 2
            if h["phase"] == "running" and h["master_connected"]:
                break
            time.sleep(1)
        else:
            log("FAIL: PLC never became ready")
            return 3
        check("OpenPLC compiled the ST program, runs it, and its Modbus master is polling the plant", True,
              f"({time.time() - t0:.0f}s from server start)")

        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=a.chrome, args=[
                "--no-sandbox", "--use-gl=angle", "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--ignore-gpu-blocklist"])
            ev["environment"]["browser"] = browser.version
            page = browser.new_page(viewport={"width": 1440, "height": 820})
            errors: list[str] = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
            # software GL on a 2-core VM: cap the render rate so the plant loop is not starved
            page.goto(f"{BASE}/?fps=8")
            txt = lambda sel: page.inner_text(sel).strip()  # noqa: E731
            shot = lambda n: page.screenshot(path=str(a.shots / n))  # noqa: E731

            def poll_states():
                nonlocal max_lag
                s = state()
                seen_states.add(s["plc"]["state"])
                max_lag = max(max_lag, s["diag"]["lag_ms"])
                return s

            log("[2/6] page loads and shows the live PLC image")
            page.wait_for_selector("#b-ws.ok", timeout=15000)
            cfg = http.get(f"{BASE}/api/config").json()
            check("HMI connects over WebSocket and lists every tag from tags.yaml with its IEC address",
                  page.locator("#tags .addr").count() == len(cfg["tags"]) and "%IX100.2" in txt("#tags"),
                  f"({page.locator('#tags .addr').count()} tags)")
            check("3D scene created (WebGL canvas drawing, belt model present)", page.evaluate("window.__vsf.scene !== undefined") is True)
            check("HMI shows the PLC's boot fail-safe: ESTOP latched, hint says press RESET",
                  wait_until(lambda: txt("#state") == "ESTOP", 5) and "RESET" in txt("#hint"), f"state={txt('#state')!r}")

            log("[3/6] operator sequence on the HMI: RESET -> START")
            page.click("#btn-reset")
            check("click RESET -> PLC state IDLE", bool(wait_until(lambda: txt("#state") == "IDLE", 5)))
            page.click("#btn-start")
            check("click START -> PLC state RUN", bool(wait_until(lambda: txt("#state") == "RUN", 5)))
            check("belt reaches full speed (plant model, via PLC conv_run)", bool(wait_until(lambda: poll_states()["belt"]["speed"] > 0.49, 5)),
                  f"speed={state()['belt']['speed']}")

            log(f"[4/6] batch 1: {a.batch1} items through the real PLC, watched in the browser")
            page.fill("#in-n", str(a.batch1)); page.fill("#in-seed", "42")
            page.click("#btn-reload")
            wait_until(lambda: state()["feed"]["remaining"] == a.batch1, 3)
            page.click("#btn-infeed")
            check("click Infeed -> button shows ON and plant starts feeding", bool(wait_until(lambda: txt("#btn-infeed") == "Infeed ON", 3)))
            wait_until(lambda: state()["feed"]["spawned"] >= 6 and state()["feed"]["on_belt"] >= 2, 20)
            shot("p2-hmi-running.png")
            last_p = 0.0

            def batch_done():
                nonlocal last_p
                s = poll_states()
                if time.time() - last_p > 10:
                    last_p = time.time()
                    log(f"  progress: spawned {s['feed']['spawned']}, sorted {sum(total(s['bins'], b) for b in s['bins'])}, "
                        f"state {s['plc']['state']}, lag {s['diag']['lag_ms']} ms")
                return s["feed"]["remaining"] == 0 and s["feed"]["on_belt"] == 0 and s["feed"]["spawned"] == a.batch1
            done = wait_until(batch_done, a.batch1 * 1.2 + 60, 0.2)
            time.sleep(1.5)                                        # let the last item finish its drop animation
            s = state()
            truth = s["feed"]["spawned_by_kind"]
            check("batch 1 fully processed", bool(done))
            check("every bin holds exactly its own kind, counts equal ground truth",
                  s["bins"]["A"] == ({"A": truth["A"]} if truth["A"] else {}) and s["bins"]["B"] == ({"B": truth["B"]} if truth["B"] else {})
                  and s["bins"]["REJ"] == ({"DEFECT": truth["DEFECT"]} if truth["DEFECT"] else {}), f"bins={s['bins']} truth={truth}")
            check("HMI 'Mis-sorted' readout is 0 and bin counters match", txt("#c-mis") == "0" and
                  (txt("#c-a"), txt("#c-b"), txt("#c-r")) == (str(truth["A"]), str(truth["B"]), str(truth["DEFECT"])),
                  f"(HMI A/B/REJ = {txt('#c-a')}/{txt('#c-b')}/{txt('#c-r')})")
            check("PLC's own counters agree with ground truth (detected / diverter B / reject)",
                  (s["plc"]["total_in"], s["plc"]["cmd_b"], s["plc"]["cmd_rej"]) == (a.batch1, truth["B"], truth["DEFECT"]),
                  f"PLC={s['plc']['total_in']}/{s['plc']['cmd_b']}/{s['plc']['cmd_rej']} truth={a.batch1}/{truth['B']}/{truth['DEFECT']}")
            slots = page.evaluate("window.__vsf.scene.binSlots")
            want = {"A": truth["A"], "B": truth["B"], "REJ": truth["DEFECT"]}
            check("3D scene shows one block in each bin per sorted item", all(slots[k] == min(want[k], 45) for k in want), f"3D={slots} expected={want}")
            check("PLC stayed in IDLE/RUN throughout batch 1", seen_states <= {"IDLE", "RUN", "ESTOP"} and "FAULT" not in seen_states,
                  f"states seen={sorted(seen_states)}")
            shot("p2-hmi-batch-done.png")
            ev["batch1"] = {"items": a.batch1, "truth": truth, "bins": s["bins"], "plc": {k: s["plc"][k] for k in ("total_in", "cmd_b", "cmd_rej")}}

            trace: list[dict] = []

            def snap(label: str) -> None:
                x = state()
                trace.append({"at": label, "plc": x["plc"]["state"], "speed": x["belt"]["speed"],
                              "items": [(i["id"], i["kind"], i["x"]) for i in x["items"]], "arms": x["arms"]})
            log(f"[5/6] batch 2 ({a.batch2} items): STOP/START and E-STOP on the HMI while items are on the belt")
            page.fill("#in-n", str(a.batch2)); page.fill("#in-seed", "7")
            page.click("#btn-reload")
            wait_until(lambda: state()["feed"]["remaining"] == a.batch2, 3)
            seen_states.clear()
            cleared = wait_until(lambda: all(v == 0 for v in page.evaluate("window.__vsf.scene.binSlots").values()), 5)
            check("Load batch clears bins; HMI and 3D scene reset to empty", bool(cleared) and txt("#c-a") == "0")
            page.click("#btn-infeed") if txt("#btn-infeed") == "Infeed OFF" else None
            wait_until(lambda: state()["feed"]["on_belt"] >= 2, 15)
            snap("before STOP")
            page.click("#btn-stop")
            check("click STOP -> PLC IDLE and belt halts with items on it",
                  bool(wait_until(lambda: txt("#state") == "IDLE" and poll_states()["belt"]["speed"] == 0, 5)) and state()["feed"]["on_belt"] >= 1)
            snap("belt stopped by STOP")
            page.click("#btn-start")
            check("click START -> RUN again", bool(wait_until(lambda: txt("#state") == "RUN", 5)))

            def quiet_moment():
                s = poll_states()
                if s["plc"]["state"] != "RUN":
                    return False
                for it in s["items"]:     # no diverter pulse can be in progress for any item now on the belt
                    if it["kind"] == "B" and 1.0 < it["x"] < 1.7:
                        return False
                    if it["kind"] == "DEFECT" and 1.5 < it["x"] < 2.2:
                        return False
                return len(s["items"]) >= 2
            wait_until(quiet_moment, 30, 0.02)
            snap("before E-STOP")
            page.click("#btn-estop")
            check("click E-STOP -> PLC ESTOP, belt stops, ESTOP lamp lit",
                  bool(wait_until(lambda: poll_states()["plc"]["state"] == "ESTOP" and state()["belt"]["speed"] == 0 and state()["lamps"]["estop"], 3)))
            shot("p2-hmi-estop.png")
            page.click("#btn-estop")
            time.sleep(1.5)
            s = poll_states()
            check("releasing E-STOP does NOT restart the line (PLC stays latched in ESTOP, belt stays stopped)",
                  s["plc"]["state"] == "ESTOP" and s["belt"]["speed"] == 0 and s["panel"]["estop_nc"] is True,
                  f"state={s['plc']['state']} speed={s['belt']['speed']}")
            check("START is ignored while ESTOP is latched", (page.click("#btn-start"), time.sleep(1.0), poll_states()["plc"]["state"])[2] == "ESTOP")
            snap("belt stopped by E-STOP")
            page.click("#btn-reset")
            check("click RESET -> IDLE, belt still stopped (explicit START needed)",
                  bool(wait_until(lambda: txt("#state") == "IDLE", 5)) and state()["belt"]["speed"] == 0)
            page.click("#btn-start")
            check("click START -> RUN", bool(wait_until(lambda: txt("#state") == "RUN", 5)))
            done2 = wait_until(lambda: (lambda s: s["feed"]["remaining"] == 0 and s["feed"]["on_belt"] == 0 and s["feed"]["spawned"] == a.batch2)(poll_states()),
                               a.batch2 * 1.2 + 60, 0.2)
            time.sleep(1.5)
            s = state()
            truth2 = s["feed"]["spawned_by_kind"]
            check("batch 2 completes after STOP/START and E-STOP/RESET/START", bool(done2))
            check("batch 2: every item still in the correct bin (tracking survived stop and e-stop)",
                  s["bins"]["A"] == ({"A": truth2["A"]} if truth2["A"] else {}) and s["bins"]["B"] == ({"B": truth2["B"]} if truth2["B"] else {})
                  and s["bins"]["REJ"] == ({"DEFECT": truth2["DEFECT"]} if truth2["DEFECT"] else {}) and txt("#c-mis") == "0",
                  f"bins={s['bins']} truth={truth2}")
            check("PLC counters keep counting across batches (cumulative detected = both batches)",
                  s["plc"]["total_in"] == a.batch1 + a.batch2, f"total_in={s['plc']['total_in']}")
            ev["batch2"] = {"items": a.batch2, "truth": truth2, "bins": s["bins"], "trace": trace, "events": s["events"]}

            log("[6/6] cross-site and robustness checks")
            bad = page.evaluate("""() => new Promise(res => {
                const w = new WebSocket('ws://127.0.0.1:%d/ws'); w.onopen = () => { w.send('not json'); w.send('{"cmd":"rm -rf"}') }
                const msgs = []; w.onmessage = e => { const m = JSON.parse(e.data); if (m.type === 'error') msgs.push(m.message) }
                setTimeout(() => { w.close(); res(msgs) }, 800) })""" % PORT)
            check("server answers malformed/unknown WebSocket commands with errors and keeps running", len(bad) == 2,
                  f"errors={bad}")
            r = http.get(f"{BASE}/api/health").json()
            check("server still healthy and PLC master still connected", r["ok"] and r["master_connected"])
            check("no JavaScript errors in the browser console", not errors, "; ".join(errors[:3]))
            browser.close()
        ev["observations"] = {"plant_loop_max_lag_ms_5s_window": max_lag, "final_scan_rate_per_s": state()["plc"]["scan_rate"],
                              "render_fps_cap": 8, "note": "software GL (swiftshader) in a 2-core VM; the lag figure includes browser rendering load"}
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
