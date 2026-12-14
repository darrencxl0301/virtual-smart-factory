#!/usr/bin/env python3
"""P4 end-to-end verification on the real OpenPLC: OPC UA, MQTT, the historian and the anomaly detectors.

Run:  python3 tools/p4_verify.py --runtime-dir ./openplc-runtime --strucpp-dir ./STruCpp
(needs `cd web && npm ci && npm run build` for the screenshot, `pip install -r requirements.txt playwright`, and a Chrome)

Story: learn what a healthy line looks like, then wear the drive out (belt_slow: 60 % speed, the PLC sees nothing wrong),
then trip the jam fault three times. Every sink is checked against the PLC's own image or against ground truth.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))
from openplc_runtime import log  # noqa: E402
from p0_verify import git_rev  # noqa: E402

PORT, OPC_PORT, MQTT_PORT = 8768, 4850, 18830
BASE = f"http://127.0.0.1:{PORT}"
OPC_URL = f"opc.tcp://127.0.0.1:{OPC_PORT}/virtual-smart-factory"
NS = "urn:virtual-smart-factory"
http = requests.Session()
http.trust_env = False


def state() -> dict:
    return http.get(f"{BASE}/api/state", timeout=5).json()


def api(path: str, **params):
    return http.get(f"{BASE}{path}", params=params, timeout=10).json()


def wait_until(pred, timeout: float, step: float = 0.05):
    t0 = time.time()
    while time.time() - t0 < timeout:
        v = pred()
        if v:
            return v
        time.sleep(step)
    return None


def opc_read(paths: list[tuple[str, str]]) -> dict:
    from asyncua import Client

    async def go():
        out = {}
        async with Client(OPC_URL, timeout=10) as c:
            idx = await c.get_namespace_index(NS)
            line = await c.nodes.objects.get_child([f"{idx}:SortingLine"])
            for folder, name in paths:
                n = await line.get_child([f"{idx}:{folder}", f"{idx}:{name}"])
                out[name] = await n.read_value()
        return out
    return asyncio.run(go())


def opc_read_folder(folder: str) -> dict:
    from asyncua import Client

    async def go():
        out = {}
        async with Client(OPC_URL, timeout=10) as c:
            idx = await c.get_namespace_index(NS)
            line = await c.nodes.objects.get_child([f"{idx}:SortingLine"])
            f = await line.get_child([f"{idx}:{folder}"])
            for n in await f.get_children():
                out[(await n.read_browse_name()).Name] = await n.read_value()
        return out
    return asyncio.run(go())


def opc_try_write() -> str:
    from asyncua import Client, ua

    async def go():
        async with Client(OPC_URL, timeout=10) as c:
            idx = await c.get_namespace_index(NS)
            line = await c.nodes.objects.get_child([f"{idx}:SortingLine"])
            n = await line.get_child([f"{idx}:Status", f"{idx}:BeltSpeed"])
            lvl = await n.read_attribute(ua.AttributeIds.UserAccessLevel)
            try:
                await n.write_value(9.9)
                return "WRITTEN"
            except ua.UaStatusCodeError as e:
                return f"{type(e).__name__} (UserAccessLevel={lvl.Value.Value})"
    return asyncio.run(go())


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--runtime-dir", type=Path, required=True)
    ap.add_argument("--strucpp-dir", type=Path, required=True)
    ap.add_argument("--chrome", default=None)
    ap.add_argument("--evidence", type=Path, default=ROOT / "docs" / "p4-evidence.json")
    ap.add_argument("--shots", type=Path, default=ROOT / "docs" / "img")
    ap.add_argument("--history-export", type=Path, default=ROOT / "docs" / "p4-history.json", help="down-sampled copy of the historian for tools/make_figures.py")
    a = ap.parse_args()
    import paho.mqtt.client as mqtt
    from websockets.sync.client import connect

    ev: dict = {"generated": time.strftime("%Y-%m-%d %H:%M:%S %Z"),
                "environment": {"runtime_commit": git_rev(a.runtime_dir), "strucpp_commit": git_rev(a.strucpp_dir),
                                "python": sys.version.split()[0]}}
    checks: list[dict] = []
    meas: dict = {}

    def check(name: str, passed: bool, detail: str = "") -> bool:
        checks.append({"name": name, "pass": bool(passed), "detail": detail})
        log(f"  {'PASS' if passed else 'FAIL'}  {name} {detail}")
        return bool(passed)

    db = ROOT / "build" / "p4-history.db"
    db.parent.mkdir(exist_ok=True)
    for suffix in ("", "-wal", "-shm"):
        Path(str(db) + suffix).unlink(missing_ok=True)
    srv_log = ROOT / "build" / "server-p4.log"
    log(f"[1/8] start server (managed OpenPLC + OPC UA :{OPC_PORT} + embedded MQTT :{MQTT_PORT} + SQLite) on :{PORT}")
    proc = subprocess.Popen([sys.executable, "-m", "server", "--port", str(PORT), "--runtime-dir", str(a.runtime_dir),
                             "--strucpp-dir", str(a.strucpp_dir), "--opcua-port", str(OPC_PORT), "--mqtt", "embedded",
                             "--mqtt-port", str(MQTT_PORT), "--history-db", str(db)],
                            cwd=ROOT, stdout=open(srv_log, "ab"), stderr=subprocess.STDOUT, start_new_session=True)
    ok = False
    msgs: list[tuple[float, str, object]] = []
    mlock = threading.Lock()
    mc = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)

    def on_msg(cl, u, m):
        try:
            p = json.loads(m.payload.decode())
        except ValueError:
            p = m.payload.decode()
        with mlock:
            msgs.append((time.time(), m.topic, p))
    mc.on_message = on_msg
    ws = None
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
        mc.connect("127.0.0.1", MQTT_PORT)
        mc.subscribe("vsf/line1/#", qos=1)
        mc.loop_start()
        ws = connect(f"ws://127.0.0.1:{PORT}/ws", origin=BASE, ping_interval=None, max_size=None)

        def drain():                        # the server pushes state at 30 Hz: read and discard, or the socket backs up
            try:
                while True:
                    ws.recv()
            except Exception:  # noqa: BLE001
                pass
        threading.Thread(target=drain, daemon=True).start()

        def cmd(**kw):
            ws.send(json.dumps(kw))

        def topic_msgs(topic: str, since: float = 0.0):
            with mlock:
                return [(t, p) for t, tp, p in msgs if tp == topic and t >= since]

        st = lambda: state()["plc"]["state"]  # noqa: E731
        alarm_keys = lambda: {a_["key"] for a_ in state()["alarms"] if a_["active"]}  # noqa: E731

        log("[2/8] RESET -> IDLE, then compare the OPC UA address space with the PLC image while nothing moves")
        cmd(cmd="press", button="reset")
        wait_until(lambda: st() == "IDLE", 6)
        time.sleep(1.5)
        s = state()
        check("telemetry thread is running with no sink errors", s["telemetry"]["samples"] > 10 and not s["telemetry"]["errors"],
              f"samples={s['telemetry']['samples']} errors={s['telemetry']['errors']}")
        nodes_in, nodes_out = opc_read_folder("Inputs"), opc_read_folder("Outputs")
        opc_io = {**nodes_in, **nodes_out}
        tags = {t["name"] for t in api("/api/config")["tags"]}
        check("OPC UA exposes every tag of plc/tags.yaml by name", set(opc_io) == tags, f"{len(opc_io)} tags")
        s = state()
        LIVE = {"scan_count": 100, "heartbeat": 100}      # free-running PLC counters: the 10 Hz sample is a moment older than the API read
        diff = {k: (opc_io[k], int(s["io"][k])) for k in tags if abs(int(opc_io[k]) - int(s["io"][k])) > LIVE.get(k, 0)}
        check("every OPC UA tag value equals the PLC image the plant sees (idle line)", not diff,
              f"differences: {diff}" if diff else f"{len(tags)}/{len(tags)} equal (the two free-running counters within {LIVE['scan_count']} counts)")
        r = opc_read([("Status", "State"), ("Status", "FaultCode")])
        check("OPC UA State / FaultCode match the server", r["State"] == "IDLE" and r["FaultCode"] == 0, str(r))
        w = opc_try_write()
        check("OPC UA nodes are read-only: a client write is refused", w.startswith("BadNotWritable") or w.startswith("BadUserAccessDenied"), w)
        retained = topic_msgs("vsf/line1/state")
        check("MQTT: the retained state topic and the 'online' status topic are there", bool(retained) and bool(topic_msgs("vsf/line1/status")),
              f"state={retained[-1][1] if retained else None}")

        meas["t_start"] = time.time()
        log("[3/8] START the line and let the detectors learn a healthy baseline (about 35 s of steady running)")
        cmd(cmd="press", button="start")
        check("line is RUNNING at full speed", bool(wait_until(lambda: st() == "RUN" and state()["belt"]["speed"] > 0.49, 6)))
        cmd(cmd="press", button="start")
        tl = time.time()
        def learned():
            d = {x["name"]: x for x in state()["telemetry"]["anomaly"]["detectors"]}
            return d["belt_speed"]["state"] != "learning" and d["scan_rate"]["state"] != "learning"
        last = 0
        while not learned() and time.time() - tl < 120:
            if time.time() - last > 8:
                last = time.time()
                d = {x["name"]: x for x in state()["telemetry"]["anomaly"]["detectors"]}
                log(f"      learning: belt_speed {d['belt_speed']['learned']}/{d['belt_speed']['need']}  scan_rate {d['scan_rate']['learned']}/{d['scan_rate']['need']}")
            time.sleep(0.5)
        d = {x["name"]: x for x in state()["telemetry"]["anomaly"]["detectors"]}
        meas["learning_s"] = round(time.time() - tl, 1)
        meas["baseline"] = {"belt_speed": d["belt_speed"]["baseline"], "scan_rate": d["scan_rate"]["baseline"]}
        check("baselines learned from the healthy line", learned(), f"after {meas['learning_s']} s: belt {d['belt_speed']['baseline']} m/s, scan {d['scan_rate']['baseline']}/s")
        check("belt-speed baseline is the commanded 0.5 m/s", abs(d["belt_speed"]["baseline"] - 0.5) < 0.02)
        time.sleep(10)
        s = state()
        quiet = [x for x in s["telemetry"]["anomaly"]["detectors"] if x["state"] == "anomaly"]
        check("no false alarm during 10 s of healthy running after learning", not quiet and not (alarm_keys() & {"anomaly_speed", "anomaly_scan", "anomaly_faults"}),
              f"states={[ (x['name'], x['state'], x['z']) for x in s['telemetry']['anomaly']['detectors']]}")

        log("[4/8] healthy batch: MQTT item events, historian and OPC UA production counters against ground truth")
        t_batch = time.time()
        cmd(cmd="reload", n=12, seed=5)
        wait_until(lambda: state()["feed"]["remaining"] == 12, 4)
        cmd(cmd="infeed", on=True)
        done = wait_until(lambda: (lambda x: x["feed"]["remaining"] == 0 and x["feed"]["on_belt"] == 0 and x["feed"]["spawned"] == 12)(state()), 120, 0.25)
        time.sleep(2.0)
        s = state()
        truth = s["feed"]["spawned_by_kind"]
        want = {"A": {"A": truth["A"]} if truth["A"] else {}, "B": {"B": truth["B"]} if truth["B"] else {}, "REJ": {"DEFECT": truth["DEFECT"]} if truth["DEFECT"] else {}}
        check("batch of 12 sorted correctly (ground truth)", bool(done) and s["bins"] == want, f"bins={s['bins']}")
        items = topic_msgs("vsf/line1/events/item", t_batch)
        check("MQTT: exactly one item event per sorted item, all marked correct", len(items) == 12 and all(p["correct"] for _, p in items), f"{len(items)} events")
        ids = sorted(p["id"] for _, p in items)
        check("MQTT item events carry distinct ids (no duplicates, no losses)", len(set(ids)) == 12, str(ids))
        hist_items = wait_until(lambda: (lambda r: len(r) >= 12 and r)(api("/api/events", kind="item", limit=500, since=t_batch - 1)["events"]), 5) or []
        check("historian: the same 12 item events are in SQLite", len(hist_items) == 12, f"{len(hist_items)} rows")
        o = opc_read([("Production", "BinA"), ("Production", "BinB"), ("Production", "Reject"), ("Production", "Total"), ("Production", "MisSorted"), ("Production", "OEE")])
        check("OPC UA production counters equal the bin counts", (o["BinA"], o["BinB"], o["Reject"], o["Total"], o["MisSorted"]) ==
              (sum(s["bins"]["A"].values()), sum(s["bins"]["B"].values()), sum(s["bins"]["REJ"].values()), 12, 0), str(o))
        check("OPC UA OEE equals the server's OEE", abs(o["OEE"] - s["oee"]["oee"]) < 0.01, f"opc={o['OEE']:.4f} server={s['oee']['oee']}")
        prod = topic_msgs("vsf/line1/production")
        check("MQTT production topic reports mis_sorted = 0 and the same OEE", bool(prod) and prod[-1][1]["mis_sorted"] == 0 and abs(prod[-1][1]["oee"] - s["oee"]["oee"]) < 0.01,
              str(prod[-1][1] if prod else None))
        meas["oee_healthy"] = {k: s["oee"][k] for k in ("availability", "performance", "quality", "oee")}

        log("[5/8] WEAR THE DRIVE: belt_slow (60 % speed). The PLC is not told and keeps running")
        t_on = time.time()
        meas["t_belt_slow_on"] = t_on
        cmd(cmd="fault", name="belt_slow", on=True)
        got = wait_until(lambda: "anomaly_speed" in alarm_keys(), 40, 0.1)
        meas["belt_slow_detect_s"] = round(time.time() - t_on, 1) if got else None
        s = state()
        sp = next(x for x in s["telemetry"]["anomaly"]["detectors"] if x["name"] == "belt_speed")
        check("anomaly detector flags the slow belt", bool(got), f"after {meas['belt_slow_detect_s']} s; window mean {sp['value']} m/s vs baseline {sp['baseline']} (z {sp['z']})")
        check("the PLC itself stayed in RUN with no fault (it cannot see this failure)", st() == "RUN" and s["plc"]["fault_code"] == 0)
        check("alarm board shows the anomaly alarm with medium severity",
              any(a_["key"] == "anomaly_speed" and a_["severity"] == "medium" and a_["active"] for a_ in s["alarms"]))
        o = opc_read([("Analytics", "AnomalyActive"), ("Analytics", "AnomalyCount"), ("Analytics", "BeltSpeedZ")])
        check("OPC UA Analytics nodes show the anomaly", o["AnomalyActive"] is True and o["AnomalyCount"] >= 1 and o["BeltSpeedZ"] < -6, str(o))
        an = [p for _, p in topic_msgs("vsf/line1/events/anomaly", t_on) if p.get("state") == "raised"]
        check("MQTT anomaly event published (QoS 1) with value, baseline and z", bool(an) and an[0]["key"] == "anomaly_speed" and an[0]["z"] < -6, str(an[:1]))
        # the historian writer flushes about once a second: poll instead of assuming the row is on disk already
        he = wait_until(lambda: [e for e in api("/api/events", kind="anomaly", limit=20, since=t_on - 1)["events"] if e["detail"].get("state") == "raised"], 5) or []
        check("historian logged the same anomaly", bool(he), str(he[:1]))
        page_shot = None
        log("      sorting under the slow belt: the PLC tracks by encoder travel, so it should still be right")
        cmd(cmd="reload", n=8, seed=7)
        wait_until(lambda: state()["feed"]["remaining"] == 8, 4)
        cmd(cmd="infeed", on=True)
        done = wait_until(lambda: (lambda x: x["feed"]["remaining"] == 0 and x["feed"]["on_belt"] == 0 and x["feed"]["spawned"] == 8)(state()), 150, 0.25)
        time.sleep(2.0)
        s = state()
        truth = s["feed"]["spawned_by_kind"]
        want = {"A": {"A": truth["A"]} if truth["A"] else {}, "B": {"B": truth["B"]} if truth["B"] else {}, "REJ": {"DEFECT": truth["DEFECT"]} if truth["DEFECT"] else {}}
        check("batch of 8 under the slow belt is still sorted correctly", bool(done) and s["bins"] == want, f"bins={s['bins']}")
        meas["oee_slow"] = {k: s["oee"][k] for k in ("availability", "performance", "quality", "oee")}
        check("what the slow belt does cost: OEE performance drops below the healthy batch",
              s["oee"]["performance"] < meas["oee_healthy"]["performance"], f"P {meas['oee_healthy']['performance']} -> {s['oee']['performance']}")
        meas["screenshot"] = None
        try:
            from playwright.sync_api import sync_playwright
            a.shots.mkdir(parents=True, exist_ok=True)
            with sync_playwright() as pw:
                br = pw.chromium.launch(executable_path=a.chrome, args=["--no-sandbox", "--use-gl=angle", "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--ignore-gpu-blocklist"])
                pg = br.new_page(viewport={"width": 1440, "height": 860})
                errs: list[str] = []
                pg.on("pageerror", lambda e: errs.append(str(e)))
                pg.goto(f"{BASE}/?fps=8")
                pg.wait_for_selector("#b-ws.ok", timeout=15000)
                pg.wait_for_selector("#tele:not([hidden])", timeout=5000)
                time.sleep(4)
                pg.screenshot(path=str(a.shots / "p4-hmi-anomaly.png"))
                meas["screenshot"] = "docs/img/p4-hmi-anomaly.png"
                tele_txt = pg.inner_text("#tele")
                check("HMI telemetry card shows the active anomaly and the three sinks", "anomaly" in tele_txt and "OPC UA" in tele_txt and "MQTT" in tele_txt and "history" in tele_txt)
                check("no JavaScript errors in the browser console", not errs, "; ".join(errs[:3]))
                br.close()
        except Exception as e:  # noqa: BLE001
            check("HMI screenshot of the telemetry card", False, f"{type(e).__name__}: {e}")

        log("[6/8] repair the drive: the anomaly must clear by itself")
        t_off = time.time()
        meas["t_belt_slow_off"] = t_off
        cmd(cmd="fault", name="belt_slow", on=False)
        got = wait_until(lambda: "anomaly_speed" not in alarm_keys(), 60, 0.2)
        meas["belt_slow_clear_s"] = round(time.time() - t_off, 1) if got else None
        check("anomaly clears after the belt is back to full speed", bool(got), f"after {meas['belt_slow_clear_s']} s")
        cl = [p for _, p in topic_msgs("vsf/line1/events/anomaly", t_off) if p.get("state") == "cleared"]
        check("MQTT 'cleared' event published", bool(cl))
        cmd(cmd="ack")

        log("[7/8] trip the jam fault three times: the 'repeated faults' rule")
        t_rep = time.time()
        for i in range(3):
            cmd(cmd="fault", name="pe_blocked", on=True)
            if not wait_until(lambda: st() == "FAULT", 8):
                check(f"fault {i + 1} reached FAULT", False)
                break
            cmd(cmd="fault", name="pe_blocked", on=False)
            time.sleep(0.5)
            cmd(cmd="press", button="reset")
            wait_until(lambda: st() == "IDLE", 6)
            cmd(cmd="press", button="start")
            wait_until(lambda: st() == "RUN", 6)
            log(f"      jam {i + 1}/3 done")
        got = wait_until(lambda: "anomaly_faults" in alarm_keys(), 10, 0.1)
        check("three faults within 5 minutes raise the 'repeated faults' alarm", bool(got))
        a4 = [p for _, p in topic_msgs("vsf/line1/events/anomaly", t_rep) if p.get("key") == "anomaly_faults" and p.get("state") == "raised"]
        check("MQTT carries the rule event with the fault count", bool(a4) and a4[0]["value"] >= 3, str(a4[:1]))
        fault_rows = lambda: [e for e in api("/api/events", kind="state", limit=200, since=t_rep - 1)["events"] if e["key"] == "FAULT"]  # noqa: E731
        fc = wait_until(lambda: len(fault_rows()) >= 3 and fault_rows(), 5) or fault_rows()
        check("historian logged all three FAULT transitions", len(fc) == 3, f"{len(fc)} state events")

        log("[8/8] historian and health")
        h = api("/api/history", signal="belt_speed", seconds=600, points=200)
        pts = [p for p in h["points"] if p["avg"] is not None]
        lo = min(p["min"] for p in pts if p["min"] > 0.05)
        check("historian series shows the slow period (a plateau near 0.3 m/s inside a 0.5 m/s history)", any(0.25 < p["avg"] < 0.36 for p in pts) and max(p["max"] for p in pts) > 0.49,
              f"{len(pts)} buckets, lowest running bucket min {lo:.3f}")
        check("history API refuses an unknown signal", http.get(f"{BASE}/api/history", params={"signal": "ts; DROP TABLE samples"}, timeout=5).status_code == 400)
        s = state()
        t = s["telemetry"]
        meas["telemetry"] = {"samples": t["samples"], "tick_ms": t["tick_ms"], "history_rows": t["history"]["rows"], "dropped": t["history"]["dropped"],
                             "mqtt_published": t["mqtt"]["published"], "opcua_writes": t["opcua"]["writes"]}
        check("no sink errors and no dropped historian rows over the whole run", not t["errors"] and t["history"]["dropped"] == 0, json.dumps(meas["telemetry"]))
        check("telemetry thread stays cheap (tick under 20 ms)", t["tick_ms"] < 20, f"{t['tick_ms']} ms")
        check("PLC reports no missed diverts through all of it", s["plc"]["missed_divert"] == 0)
        exp = {"note": "down-sampled export of the SQLite historian from this run (1 bucket = about 0.35 s); the .db itself is not committed",
               "belt_speed": api("/api/history", signal="belt_speed", seconds=900, points=300),
               "scan_rate": api("/api/history", signal="scan_rate", seconds=900, points=300),
               "events": api("/api/events", limit=500, since=meas["t_start"] - 5)["events"]}
        exp["events"] = [e for e in exp["events"] if e["kind"] in ("anomaly", "state")]
        a.history_export.write_text(json.dumps(exp, indent=1))
        ev["measurements"] = meas
        ok = all(c["pass"] for c in checks)
    finally:
        try:
            mc.loop_stop()
            if ws:
                ws.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            proc.wait(30)
        except Exception:  # noqa: BLE001
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except Exception:  # noqa: BLE001
                pass
        ev["checks"], ev["all_passed"] = checks, ok
        ev.setdefault("measurements", meas)
        a.evidence.parent.mkdir(parents=True, exist_ok=True)
        a.evidence.write_text(json.dumps(ev, indent=2))
        log(f"RESULT: {sum(c['pass'] for c in checks)}/{len(checks)} checks passed -> {a.evidence}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
