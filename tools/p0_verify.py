#!/usr/bin/env python3
"""P0 verification: real OpenPLC Runtime v4 <-> Modbus TCP <-> plant register table.

Architecture under test (PLC is the Modbus MASTER, plant is the SLAVE):
    plant register table --(FC2 poll)--> OpenPLC --(ST logic)--> (FC15/FC16 write)--> plant

Run:  python3 tools/p0_verify.py --runtime-dir /path/to/openplc-runtime --strucpp-dir /path/to/STruCpp
Writes docs/p0-evidence.json and prints a pass/fail summary. Exit code 0 only if all checks pass.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import signal
import socket
import ssl
import statistics
import subprocess
import sys
import time
from pathlib import Path

import requests
import urllib3
from requests.adapters import HTTPAdapter

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))
from bridge.register_server import RegisterServer, RegisterTable  # noqa: E402
from build_bundle import build  # noqa: E402

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)  # pinned by fingerprint below

# ---- tag map: single source of truth for this probe (mirrors plc/conveyor.st + plc/modbus_master.json)
DI = {"start": 0, "stop_nc": 1, "estop_nc": 2, "reset": 3, "pe_entry": 4}
CO = {"conv_run": 0, "lamp_run": 1, "lamp_fault": 2, "lamp_estop": 3}
HR = {"state": 0, "scan": 1}
STATE = {"IDLE": 0, "RUN": 1, "FAULT": 2, "ESTOP": 3}

# Throwaway account on a local, disposable runtime instance; never reuse for anything real.
TEST_CREDS = ("vsf", "vsf-p0-Passw0rd!")
PLANT_PORT = 5021
API = "https://127.0.0.1:8443/api"


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


class Pinned(HTTPAdapter):
    """Loopback runtime uses a self-signed cert: pin its SHA-256 fingerprint instead of trusting blindly."""

    def __init__(self, fingerprint: str, **kw):
        self._fp = fingerprint
        super().__init__(**kw)

    def init_poolmanager(self, *a, **kw):
        kw["assert_fingerprint"] = self._fp
        super().init_poolmanager(*a, **kw)


class Runtime:
    def __init__(self, runtime_dir: Path, logfile: Path):
        self.dir, self.logfile, self.proc, self.s, self.token = runtime_dir, logfile, None, None, None

    def start(self) -> None:
        log("starting OpenPLC runtime (start_openplc.sh)")
        self.proc = subprocess.Popen(["bash", "./start_openplc.sh"], cwd=self.dir, stdout=open(self.logfile, "ab"),
                                     stderr=subprocess.STDOUT, start_new_session=True)
        for _ in range(120):
            try:
                with socket.create_connection(("127.0.0.1", 8443), timeout=1):
                    break
            except OSError:
                time.sleep(0.5)
        else:
            raise RuntimeError("runtime API did not come up on :8443 (see runtime log)")
        pem = ssl.get_server_certificate(("127.0.0.1", 8443))
        fp = hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest()
        self.s = requests.Session()
        self.s.trust_env = False  # loopback must not go through the sandbox proxy
        self.s.verify = False
        self.s.mount("https://", Pinned(fp))
        for _ in range(60):
            try:
                # /api/ping needs a JWT on v4.4.1: 401 still proves the API server is up
                if self.s.get(f"{API}/ping", timeout=2).status_code in (200, 401):
                    return
            except requests.RequestException:
                pass
            time.sleep(0.5)
        raise RuntimeError("runtime /api/ping never answered")

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            os.killpg(os.getpgid(self.proc.pid), signal.SIGTERM)
            try:
                self.proc.wait(15)
            except subprocess.TimeoutExpired:
                os.killpg(os.getpgid(self.proc.pid), signal.SIGKILL)
        self.proc = None

    def login(self, user: str, pw: str) -> None:
        r = self.s.post(f"{API}/create-user", json={"username": user, "password": pw, "role": "admin"}, timeout=10)
        if r.status_code not in (201, 401, 409):
            raise RuntimeError(f"create-user: {r.status_code} {r.text[:200]}")
        r = self.s.post(f"{API}/login", json={"username": user, "password": pw}, timeout=10)
        r.raise_for_status()
        self.token = r.json()["access_token"]
        self.s.headers["Authorization"] = f"Bearer {self.token}"

    def upload_and_wait(self, zip_path: Path, timeout: int = 420) -> dict:
        with open(zip_path, "rb") as f:
            r = self.s.post(f"{API}/upload-file", files={"file": ("program.zip", f, "application/zip")}, timeout=60)
        log(f"upload -> {r.status_code} {r.text[:120]}")
        t0, last = time.time(), None
        while time.time() - t0 < timeout:
            st = self.s.get(f"{API}/compilation-status", timeout=10).json()
            if st["status"] != last:
                log(f"compile status: {st['status']} ({time.time() - t0:.0f}s)")
                last = st["status"]
            if st["status"] in ("SUCCESS", "FAILED"):
                return st
            time.sleep(1)
        raise RuntimeError("compilation timed out")

    def plc_status(self) -> str:
        r = self.s.get(f"{API}/status", timeout=5)
        try:
            return str(r.json().get("status", r.json()))
        except ValueError:
            return r.text.strip()

    def start_plc(self) -> None:
        self.s.get(f"{API}/start-plc", timeout=20)
        for _ in range(60):
            if "RUNNING" in self.plc_status().upper():
                return
            time.sleep(0.5)
        raise RuntimeError(f"PLC never reached RUNNING (status={self.plc_status()})")

    def stop_plc(self) -> None:
        self.s.get(f"{API}/stop-plc", timeout=20)


def wait_until(pred, timeout=3.0, step=0.002) -> float | None:
    t0 = time.perf_counter()
    while time.perf_counter() - t0 < timeout:
        if pred():
            return time.perf_counter() - t0
        time.sleep(step)
    return None


class Plant:
    """Stand-in for the real plant simulator: owns the field-side register table."""

    def __init__(self):
        self.t = RegisterTable()
        self.srv = RegisterServer(self.t, port=PLANT_PORT)

    def healthy_idle(self):
        for k in ("stop_nc", "estop_nc"):
            self.t.set_di(DI[k], True)
        for k in ("start", "reset", "pe_entry"):
            self.t.set_di(DI[k], False)

    def pulse(self, name: str, ms: int = 150):
        self.t.set_di(DI[name], True)
        time.sleep(ms / 1000)
        self.t.set_di(DI[name], False)

    def state(self) -> int:
        return self.t.get_hr(HR["state"])

    def run_cmd(self) -> bool:
        return self.t.get_coil(CO["conv_run"])


def pct(xs, p):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(p / 100 * (len(xs) - 1))))]


def stats_ms(xs_s):
    xs = [x * 1000 for x in xs_s]
    if not xs:
        return {"n": 0}
    return {"n": len(xs), "min": round(min(xs), 1), "p50": round(statistics.median(xs), 1),
            "p95": round(pct(xs, 95), 1), "max": round(max(xs), 1)}


def git_rev(path: Path) -> str:
    try:
        return subprocess.run(["git", "-C", str(path), "rev-parse", "HEAD"], capture_output=True, text=True,
                              check=True).stdout.strip()
    except Exception:  # noqa: BLE001
        return "unknown"


def functional_checks(p: Plant, checks: list) -> None:
    def check(name: str, ok: bool, detail: str = ""):
        checks.append({"name": name, "pass": bool(ok), "detail": detail})
        log(f"  {'PASS' if ok else 'FAIL'}  {name} {detail}")

    p.healthy_idle()
    time.sleep(0.6)
    boot_state = p.state()  # first scan may see all-zero inputs -> NC E-stop loop reads open -> ESTOP latched (fail-safe)
    log(f"  boot state observed: {boot_state} (3=ESTOP latched is the expected fail-safe)")
    p.pulse("reset")
    check("boot: explicit RESET required, then IDLE with conveyor off",
          wait_until(lambda: p.state() == STATE["IDLE"], 2) is not None and not p.run_cmd(), f"boot_state={boot_state}")

    p.pulse("start")
    check("START -> RUN, conveyor energised", wait_until(lambda: p.state() == STATE["RUN"] and p.run_cmd(), 2) is not None)

    p.t.set_di(DI["stop_nc"], False)
    check("STOP (NC opened) -> IDLE", wait_until(lambda: p.state() == STATE["IDLE"] and not p.run_cmd(), 2) is not None)
    p.t.set_di(DI["stop_nc"], True)

    p.pulse("start")
    wait_until(lambda: p.state() == STATE["RUN"], 2)
    t0 = time.perf_counter()
    p.t.set_di(DI["pe_entry"], True)  # photo-eye stuck blocked while running = jam
    dt = wait_until(lambda: p.state() == STATE["FAULT"], 3)
    check("jam: TON(500 ms) -> FAULT", dt is not None and 0.45 <= (time.perf_counter() - t0) <= 1.2,
          f"after {time.perf_counter() - t0:.3f}s")
    check("fault de-energises conveyor + lamp", not p.run_cmd() and p.t.get_coil(CO["lamp_fault"]))
    p.t.set_di(DI["pe_entry"], False)
    time.sleep(0.2)
    check("fault is latched (no self-recovery)", p.state() == STATE["FAULT"])
    p.pulse("reset")
    check("RESET clears fault -> IDLE", wait_until(lambda: p.state() == STATE["IDLE"], 2) is not None)

    p.pulse("start")
    wait_until(lambda: p.state() == STATE["RUN"], 2)
    p.t.set_di(DI["estop_nc"], False)
    check("E-STOP from RUN preempts -> ESTOP", wait_until(lambda: p.state() == STATE["ESTOP"] and not p.run_cmd(), 2) is not None)
    p.t.set_di(DI["estop_nc"], True)
    time.sleep(0.3)
    check("E-STOP release does NOT auto-restart", p.state() == STATE["ESTOP"] and not p.run_cmd())
    p.pulse("start")
    time.sleep(0.3)
    check("START ignored while ESTOP latched", p.state() == STATE["ESTOP"])
    p.pulse("reset")
    check("RESET after E-STOP -> IDLE (still not running)", wait_until(lambda: p.state() == STATE["IDLE"], 2) is not None and not p.run_cmd())

    p.t.set_di(DI["estop_nc"], False)
    check("E-STOP from IDLE -> ESTOP", wait_until(lambda: p.state() == STATE["ESTOP"], 2) is not None)
    p.t.set_di(DI["estop_nc"], True)
    p.pulse("reset")
    wait_until(lambda: p.state() == STATE["IDLE"], 2)


def timing(p: Plant, n: int = 30) -> dict:
    log(f"timing: {n} START->RUN and STOP->IDLE round trips")
    rise, fall = [], []
    for _ in range(n):
        t0 = time.perf_counter_ns()
        p.t.set_di(DI["start"], True)
        t1 = p.t.wait_for_write("co", CO["conv_run"], 1, t0, 2)
        p.t.set_di(DI["start"], False)
        if t1:
            rise.append((t1 - t0) / 1e9)
        time.sleep(0.12)
        t0 = time.perf_counter_ns()
        p.t.set_di(DI["stop_nc"], False)
        t1 = p.t.wait_for_write("co", CO["conv_run"], 0, t0, 2)
        p.t.set_di(DI["stop_nc"], True)
        if t1:
            fall.append((t1 - t0) / 1e9)
        time.sleep(0.12)
    log("timing: 5 s window for scan rate + master write cadence")
    s0, w0 = p.t.get_hr(HR["scan"]), time.perf_counter()
    mark = time.perf_counter_ns()
    time.sleep(5.0)
    s1, w1 = p.t.get_hr(HR["scan"]), time.perf_counter()
    scans = ((s1 - s0) % 65536) / (w1 - w0)
    times = sorted(t for (t, k, a, _v) in p.t.write_log if k == "hr" and a == HR["scan"] and t >= mark)
    gaps = [(b - a) / 1e9 for a, b in zip(times, times[1:])]
    return {"start_to_run_ms": stats_ms(rise), "stop_to_idle_ms": stats_ms(fall),
            "plc_scans_per_s": round(scans, 1), "plc_target_scan_ms": 20,
            "master_write_interval_ms": stats_ms(gaps) if gaps else None}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--runtime-dir", type=Path, required=True)
    ap.add_argument("--strucpp-dir", type=Path, required=True)
    ap.add_argument("--evidence", type=Path, default=ROOT / "docs" / "p0-evidence.json")
    a = ap.parse_args()

    ev: dict = {"generated": time.strftime("%Y-%m-%d %H:%M:%S %Z"), "checks": [], "environment": {
        "runtime_version": (a.runtime_dir / "VERSION").read_text().strip(), "runtime_commit": git_rev(a.runtime_dir),
        "strucpp_commit": git_rev(a.strucpp_dir), "python": sys.version.split()[0], "host_cores": os.cpu_count()}}
    log("[1/6] build bundle (ST -> STruC++ -> program.zip)")
    ev["bundle"] = build(ROOT / "plc/conveyor.st", ROOT / "plc/modbus_master.json", ROOT / "build/program.zip", a.strucpp_dir)

    rt = Runtime(a.runtime_dir, ROOT / "build/runtime.log")
    plant = Plant()
    plant.healthy_idle()
    plant.srv.start()
    log(f"plant register server listening on :{PLANT_PORT}")
    ok = False
    try:
        log("[2/6] start runtime, create user, upload + compile")
        rt.start()
        rt.login(*TEST_CREDS)
        st = rt.upload_and_wait(ROOT / "build/program.zip")
        ev["compile"] = {"status": st["status"], "exit_code": st.get("exit_code"), "log_tail": st.get("logs", [])[-6:]}
        if st["status"] != "SUCCESS":
            log("compile FAILED:\n" + "\n".join(st.get("logs", [])[-25:]))
            return 2
        log("[3/6] start PLC and run functional scenarios")
        rt.start_plc()
        if wait_until(lambda: plant.srv.connections > 0, 8, 0.05) is None:
            tail = [l for l in (ROOT / "build/runtime.log").read_text().splitlines() if "MODBUS_MASTER" in l][-6:]
            log("FAIL: OpenPLC modbus master never connected to the plant. Log:\n" + "\n".join(tail))
            ev["fatal"] = "master never connected"
            return 3
        time.sleep(1.0)
        ev["plc_connected_to_plant"] = plant.srv.connections
        functional_checks(plant, ev["checks"])
        log("[4/6] timing evidence")
        ev["timing"] = timing(plant)
        log(f"  timing: {json.dumps(ev['timing'])}")

        log("[5/6] persistence: stop runtime, start again, NO re-upload")
        rt.stop()
        time.sleep(1)
        plant.healthy_idle()
        rt.start()
        rt.login(*TEST_CREDS)
        status_after = rt.plc_status()
        ev["persistence"] = {"status_after_restart": status_after}
        if "RUNNING" not in status_after.upper():
            rt.start_plc()
        time.sleep(1.0)
        plant.pulse("reset")  # same fail-safe boot latch as a cold start
        time.sleep(0.3)
        plant.pulse("start")
        persisted = wait_until(lambda: plant.state() == STATE["RUN"] and plant.run_cmd(), 3) is not None
        ev["persistence"]["program_and_master_config_survived_restart"] = persisted
        ev["checks"].append({"name": "program + modbus_master config survive runtime restart", "pass": persisted, "detail": f"status={status_after}"})
        log(f"  {'PASS' if persisted else 'FAIL'}  program + modbus_master config survive runtime restart (status={status_after})")
        plant.t.set_di(DI["stop_nc"], False)
        time.sleep(0.3)
        plant.t.set_di(DI["stop_nc"], True)
        ok = all(c["pass"] for c in ev["checks"])
    finally:
        log("[6/6] cleanup")
        try:
            rt.stop_plc()
        except Exception:  # noqa: BLE001
            pass
        rt.stop()
        plant.srv.stop()
        ev["all_passed"] = ok
        a.evidence.parent.mkdir(parents=True, exist_ok=True)
        a.evidence.write_text(json.dumps(ev, indent=2))
        n_ok = sum(c["pass"] for c in ev["checks"])
        log(f"RESULT: {n_ok}/{len(ev['checks'])} checks passed -> {a.evidence}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
