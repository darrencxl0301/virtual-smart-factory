"""Optionally launch and drive a local OpenPLC Runtime v4 so `python3 -m server` is a one-command demo.

Runs in a background thread and reports progress through Simulation.phase, which the HMI shows.
Skipped when no --runtime-dir is given (then an external OpenPLC master is expected to connect to :5021).
"""
from __future__ import annotations

import json
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

from bridge import tags as tagmod  # noqa: E402
from build_bundle import build  # noqa: E402
from openplc_runtime import TEST_CREDS, Runtime, log  # noqa: E402

from .sim import Simulation  # noqa: E402


class ManagedRuntime:
    def __init__(self, sim: Simulation, runtime_dir: Path, strucpp_dir: Path, st: Path | None = None) -> None:
        self.sim, self.runtime_dir, self.strucpp_dir = sim, Path(runtime_dir), Path(strucpp_dir)
        self.st = st or ROOT / "plc" / "sorting_line.st"
        self.rt: Runtime | None = None
        self._thread: threading.Thread | None = None

    def _phase(self, phase: str, detail: str = "") -> None:
        self.sim.phase, self.sim.phase_detail = phase, detail
        log(f"PLC phase: {phase} {detail}")

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="managed-runtime", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        try:
            build_dir = ROOT / "build"
            build_dir.mkdir(exist_ok=True)
            self._phase("building", "ST -> C++ (STruC++)")
            conf = build_dir / "sorting_line.master.json"
            conf.write_text(json.dumps(tagmod.master_config(self.sim.tags), indent=2))
            build(self.st, conf, build_dir / "sorting_line.zip", self.strucpp_dir)
            self._phase("starting-runtime", "OpenPLC Runtime v4")
            self.rt = Runtime(self.runtime_dir, build_dir / "runtime.log")
            self.rt.start()
            self.rt.login(*TEST_CREDS)
            self._phase("compiling", "uploading program, compiling on the runtime")
            st = self.rt.upload_and_wait(build_dir / "sorting_line.zip")
            if st["status"] != "SUCCESS":
                self._phase("error", "compile failed: " + " | ".join(st.get("logs", [])[-3:]))
                return
            self._phase("starting-plc")
            self.rt.start_plc()
            self._phase("running", "PLC running; it boots in ESTOP until RESET is pressed (fail-safe)")
        except Exception as e:  # noqa: BLE001 - surface any start-up failure in the HMI instead of dying silently
            self._phase("error", f"{type(e).__name__}: {e}")

    def stop(self) -> None:
        if self.rt:
            try:
                self.rt.stop_plc()
            except Exception:  # noqa: BLE001
                pass
            self.rt.stop()
