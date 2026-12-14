"""python3 -m server [--runtime-dir DIR --strucpp-dir DIR] [--host 127.0.0.1] [--port 8000]"""
from __future__ import annotations

import argparse
import os
from pathlib import Path

import uvicorn

from .app import create_app


def main() -> None:
    ap = argparse.ArgumentParser(prog="python3 -m server")
    ap.add_argument("--host", default="127.0.0.1", help="bind address (loopback by default: the HMI can drive the line)")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--runtime-dir", type=Path, default=os.environ.get("VSF_RUNTIME_DIR"),
                    help="OpenPLC Runtime v4 checkout: start it, upload the ST program and run it automatically")
    ap.add_argument("--strucpp-dir", type=Path, default=os.environ.get("VSF_STRUCPP_DIR"),
                    help="STruC++ checkout used to compile the ST program (required with --runtime-dir)")
    t = ap.add_argument_group("telemetry (P4): OPC UA, MQTT, SQLite historian, anomaly detection; all off unless asked for")
    t.add_argument("--telemetry", action="store_true", help="enable everything with defaults: OPC UA :4840, embedded MQTT broker :1883, data/history.db")
    t.add_argument("--opcua-port", type=int, default=None, help="serve OPC UA on this port (loopback)")
    t.add_argument("--mqtt", default=None, metavar="URL|embedded", help="publish to this broker (mqtt://host:1883) or 'embedded' to start a local one")
    t.add_argument("--mqtt-port", type=int, default=1883, help="port of the embedded broker")
    t.add_argument("--history-db", type=Path, default=None, help="SQLite historian file")
    a = ap.parse_args()
    if a.telemetry:
        a.opcua_port = a.opcua_port or 4840
        a.mqtt = a.mqtt or "embedded"
        a.history_db = a.history_db or Path("data/history.db")
    from .sim import Simulation
    sim = Simulation()
    managed = None
    if a.runtime_dir:
        if not a.strucpp_dir:
            ap.error("--runtime-dir needs --strucpp-dir")
        from .managed import ManagedRuntime
        managed = ManagedRuntime(sim, Path(a.runtime_dir), Path(a.strucpp_dir))
    else:
        sim.phase, sim.phase_detail = "external", "waiting for an OpenPLC Modbus master to connect on :%d" % sim.tags.port
    if a.opcua_port or a.mqtt or a.history_db:
        from .telemetry import Telemetry
        Telemetry(sim, history_db=a.history_db, opcua_port=a.opcua_port, mqtt=a.mqtt, mqtt_port=a.mqtt_port)
    uvicorn.run(create_app(sim, managed), host=a.host, port=a.port, log_level="warning")


if __name__ == "__main__":
    main()
