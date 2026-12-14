"""FastAPI app: REST snapshot + one WebSocket that streams plant state and accepts HMI commands."""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .sim import BUTTONS, Simulation

ROOT = Path(__file__).resolve().parent.parent
WEB_DIST = ROOT / "web" / "dist"
PUSH_HZ = 30
DEV_ORIGINS = {"localhost:5173", "127.0.0.1:5173"}      # Vite dev server


def origin_allowed(origin: str | None, host: str | None) -> bool:
    """Block cross-site WebSocket hijacking: a web page on another origin must not be able to drive the line."""
    if not origin:
        return True                                      # non-browser clients (tests, scripts)
    o = urlparse(origin).netloc
    return o == host or o in DEV_ORIGINS


def apply_command(sim: Simulation, msg: dict) -> str | None:
    """Execute one HMI command; returns an error string or None."""
    cmd = msg.get("cmd")
    if cmd == "press" and msg.get("button") in BUTTONS:
        sim.press(msg["button"])
    elif cmd == "estop" and isinstance(msg.get("engaged"), bool):
        sim.estop(msg["engaged"])
    elif cmd == "infeed" and isinstance(msg.get("on"), bool):
        sim.infeed(msg["on"])
    elif cmd == "endless" and isinstance(msg.get("on"), bool):
        sim.set_endless(msg["on"])
    elif cmd == "fault" and isinstance(msg.get("on"), bool):
        try:
            sim.set_fault(str(msg.get("name")), msg["on"])
        except ValueError as e:
            return str(e)
    elif cmd == "ack" and (msg.get("id") is None or isinstance(msg.get("id"), int)):
        sim.ack(msg.get("id"))
    elif cmd == "relearn":
        if not sim.telemetry:
            return "telemetry is not enabled"
        sim.telemetry.reset_anomaly()
    elif cmd == "reload":
        try:
            sim.reload(int(msg.get("n", 30)), int(msg.get("seed", 42)))
        except (TypeError, ValueError):
            return "reload needs integer n and seed"
    else:
        return f"unknown or malformed command: {str(msg)[:80]}"
    return None


def create_app(sim: Simulation | None = None, managed=None, serve_modbus: bool = True) -> FastAPI:
    sim = sim or Simulation(serve_modbus=serve_modbus)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        sim.start()
        if managed:
            managed.start()
        if sim.telemetry:
            sim.telemetry.start()
        yield
        if sim.telemetry:
            sim.telemetry.stop()
        if managed:
            managed.stop()
        sim.stop()

    app = FastAPI(title="virtual-smart-factory", lifespan=lifespan)
    app.state.sim = sim

    @app.get("/api/health")
    def health():
        s = sim.snapshot()
        return {"ok": True, "phase": s["plc"]["phase"], "master_connected": s["plc"]["master_connected"],
                "lag_ms": s["diag"]["lag_ms"]}

    @app.get("/api/state")
    def state():
        return sim.snapshot()

    def _hist():
        t = sim.telemetry
        if not t or not t.hist:
            raise HTTPException(503, "historian not enabled (start with --telemetry or --history-db)")
        return t.hist

    @app.get("/api/telemetry")
    def telemetry():
        if not sim.telemetry:
            return {"enabled": False}
        return sim.telemetry.status()

    @app.get("/api/history")
    def history(signal: str = "belt_speed", seconds: float = 120, points: int = 120):
        try:
            return _hist().history(signal, seconds, points)
        except ValueError as e:
            raise HTTPException(400, str(e))

    @app.get("/api/events")
    def events(kind: str | None = None, limit: int = 50, since: float | None = None):
        return {"events": _hist().events(kind, limit, since)}

    @app.get("/api/config")
    def config():
        return sim.config()

    @app.websocket("/ws")
    async def ws(ws: WebSocket):
        if not origin_allowed(ws.headers.get("origin"), ws.headers.get("host")):
            await ws.close(code=1008)
            return
        await ws.accept()
        await ws.send_text(json.dumps({"type": "config", **sim.config()}))

        async def sender():
            while True:
                await ws.send_text(json.dumps({"type": "state", **sim.snapshot()}))
                await asyncio.sleep(1 / PUSH_HZ)

        async def receiver():
            while True:
                try:
                    msg = json.loads(await ws.receive_text())
                    err = apply_command(sim, msg) if isinstance(msg, dict) else "expected a JSON object"
                except json.JSONDecodeError:
                    err = "invalid JSON"
                if err:
                    await ws.send_text(json.dumps({"type": "error", "message": err}))

        tasks = [asyncio.create_task(sender()), asyncio.create_task(receiver())]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        except WebSocketDisconnect:
            pass
        finally:
            for t in tasks:
                t.cancel()

    if WEB_DIST.exists():
        app.mount("/", StaticFiles(directory=WEB_DIST, html=True), name="web")
    else:
        @app.get("/", response_class=HTMLResponse)
        def no_ui():
            return ("<h3>virtual-smart-factory</h3><p>The API is up (<a href='/api/state'>/api/state</a>), but the web UI "
                    "is not built. Run <code>cd web &amp;&amp; npm ci &amp;&amp; npm run build</code> and reload.</p>")

    return app
