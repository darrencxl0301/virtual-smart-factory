#!/usr/bin/env python3
"""Record docs/img/demo.gif: a real OpenPLC run driven through the HMI in headless Chrome.

Sequence: boot latch -> RESET -> START -> sort a batch -> inject a stuck photo-eye -> FAULT + alarm -> clear -> RESET -> START.
Run:  python3 tools/record_demo.py --runtime-dir ./openplc-runtime --strucpp-dir ./STruCpp [--chrome /usr/bin/google-chrome]
Needs ffmpeg, playwright and the built web UI.
"""
from __future__ import annotations

import argparse
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
from openplc_runtime import log  # noqa: E402

PORT = 8767
BASE = f"http://127.0.0.1:{PORT}"
http = requests.Session()
http.trust_env = False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--runtime-dir", type=Path, required=True)
    ap.add_argument("--strucpp-dir", type=Path, required=True)
    ap.add_argument("--chrome", default=None)
    ap.add_argument("--out", type=Path, default=ROOT / "docs" / "img" / "demo.gif")
    ap.add_argument("--width", type=int, default=800)
    a = ap.parse_args()
    from playwright.sync_api import sync_playwright

    frames = Path(tempfile.mkdtemp(prefix="vsf-demo-"))
    proc = subprocess.Popen([sys.executable, "-m", "server", "--port", str(PORT), "--runtime-dir", str(a.runtime_dir),
                             "--strucpp-dir", str(a.strucpp_dir)], cwd=ROOT, stdout=open(ROOT / "build" / "server-demo.log", "ab"),
                            stderr=subprocess.STDOUT, start_new_session=True)
    try:
        t0 = time.time()
        while True:
            try:
                h = http.get(f"{BASE}/api/health", timeout=3).json()
                if h["phase"] == "running" and h["master_connected"]:
                    break
                if h["phase"] == "error":
                    log("FAIL: PLC start-up error")
                    return 2
            except requests.RequestException:
                pass
            if time.time() - t0 > 600:
                log("FAIL: PLC never ready")
                return 3
            time.sleep(1)
        n = 0
        with sync_playwright() as pw:
            b = pw.chromium.launch(executable_path=a.chrome, args=["--no-sandbox", "--use-gl=angle", "--use-angle=swiftshader",
                                                                   "--enable-unsafe-swiftshader", "--ignore-gpu-blocklist"])
            page = b.new_page(viewport={"width": 1200, "height": 720})
            page.goto(f"{BASE}/?fps=10")
            page.wait_for_selector("#b-ws.ok", timeout=15000)
            st = lambda: http.get(f"{BASE}/api/state", timeout=5).json()  # noqa: E731
            rec_start = time.time()

            def hold(seconds: float = 0.0, until=None, cap: float = 40.0):
                nonlocal n
                end = time.time() + (seconds or cap)
                while time.time() < end:
                    if until and until():
                        end = min(end, time.time() + 0.8)
                        until = None                      # linger a moment on the result
                    page.screenshot(path=str(frames / f"{n:04d}.jpg"), type="jpeg", quality=70)
                    n += 1

            log("recording")
            hold(1.5)
            page.click("#btn-reset"); hold(1.0)
            page.click("#btn-start"); hold(1.0)
            page.fill("#in-n", "12"); page.fill("#in-seed", "11"); page.click("#btn-reload")
            page.click("#btn-infeed")
            hold(until=lambda: st()["feed"]["remaining"] == 0 and st()["feed"]["on_belt"] == 0 and st()["feed"]["spawned"] == 12, cap=40)
            hold(1.0)
            page.click("#f-pe_blocked")
            hold(until=lambda: st()["plc"]["state"] == "FAULT", cap=8)
            hold(2.0)
            page.click("#f-pe_blocked"); page.click("#btn-reset"); hold(1.0)
            page.click("#btn-ack"); page.click("#btn-start"); hold(1.5)
            total = time.time() - rec_start
            b.close()
        fps = max(1.0, n / total)
        log(f"{n} frames in {total:.0f}s ({fps:.1f} fps); encoding GIF")
        a.out.parent.mkdir(parents=True, exist_ok=True)
        vf = f"fps={fps:.2f},scale={a.width}:-1:flags=lanczos"
        pal = frames / "pal.png"
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-framerate", f"{fps:.2f}", "-i", str(frames / "%04d.jpg"),
                        "-vf", f"{vf},palettegen=max_colors=96:stats_mode=diff", str(pal)], check=True)
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-framerate", f"{fps:.2f}", "-i", str(frames / "%04d.jpg"), "-i", str(pal),
                        "-lavfi", f"{vf}[x];[x][1:v]paletteuse=dither=bayer:bayer_scale=4:diff_mode=rectangle", str(a.out)], check=True)
        log(f"wrote {a.out} ({a.out.stat().st_size / 1e6:.1f} MB)")
        return 0
    finally:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            proc.wait(30)
        except Exception:  # noqa: BLE001
            pass
        shutil.rmtree(frames, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
