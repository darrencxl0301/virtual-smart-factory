"""OPC UA server (asyncua) that publishes the line as a read-only information model.

Address space (namespace ``urn:virtual-smart-factory``)::

    Objects / SortingLine / Inputs      plant -> PLC tags, named and typed from plc/tags.yaml
                          / Outputs     PLC -> plant tags, from plc/tags.yaml
                          / Status      State, FaultCode, BeltSpeed, ScanRate, PlantLagMs, LinkOk, ItemsOnBelt ...
                          / Production  bin counts, mis-sorted, OEE and its three factors
                          / Alarms      ActiveCount, UnacknowledgedCount
                          / Analytics   AnomalyActive, AnomalyCount, per-detector state

Every node is read-only for clients (AccessLevel CurrentRead): an OPC UA client can observe the line and subscribe to
changes but cannot command it. Control stays in the PLC. The server listens on loopback with no security policy; it is a
local demo endpoint, see docs/P4.md.
"""
from __future__ import annotations

import asyncio
import threading
from typing import Any

from asyncua import Server, ua

from bridge.tags import TagMap

NS = "urn:virtual-smart-factory"
VT = {"bool": ua.VariantType.Boolean, "u16": ua.VariantType.UInt16, "i32": ua.VariantType.Int32,
      "u32": ua.VariantType.UInt32, "f64": ua.VariantType.Double, "str": ua.VariantType.String}
AREA_TYPE = {"di": "bool", "co": "bool", "ir": "u16", "hr": "u16"}

# (folder, node name, type, key in the flat value dict built by Telemetry)
STATIC_NODES = [
    ("Status", "State", "str"), ("Status", "FaultCode", "u16"), ("Status", "Running", "bool"), ("Status", "BeltSpeed", "f64"),
    ("Status", "ScanRate", "f64"), ("Status", "PlantLagMs", "f64"), ("Status", "LinkOk", "bool"), ("Status", "ItemsOnBelt", "u16"),
    ("Status", "Phase", "str"),
    ("Production", "BinA", "u32"), ("Production", "BinB", "u32"), ("Production", "Reject", "u32"), ("Production", "Total", "u32"),
    ("Production", "MisSorted", "u32"), ("Production", "Availability", "f64"), ("Production", "Performance", "f64"),
    ("Production", "Quality", "f64"), ("Production", "OEE", "f64"),
    ("Alarms", "ActiveCount", "u16"), ("Alarms", "UnacknowledgedCount", "u16"),
    ("Analytics", "AnomalyActive", "bool"), ("Analytics", "AnomalyCount", "u32"), ("Analytics", "BeltSpeedBaseline", "f64"),
    ("Analytics", "BeltSpeedZ", "f64"), ("Analytics", "ScanRateZ", "f64"),
]


def node_spec(tags: TagMap) -> list[tuple[str, str, str]]:
    spec = [("Inputs" if t.direction == "plant_to_plc" else "Outputs", t.name, AREA_TYPE[t.area]) for t in tags.tags]
    return spec + STATIC_NODES


def _variant(vt: str, v: Any) -> ua.Variant:
    if vt == "bool":
        v = bool(v)
    elif vt in ("u16", "u32", "i32"):
        v = int(v or 0) & (0xFFFF if vt == "u16" else 0xFFFFFFFF)
    elif vt == "f64":
        v = float("nan") if v is None else float(v)
    else:
        v = str(v)
    return ua.Variant(v, VT[vt])


class OpcUaPublisher:
    def __init__(self, tags: TagMap, host: str = "127.0.0.1", port: int = 4840, path: str = "virtual-smart-factory") -> None:
        self.spec = node_spec(tags)
        self.host, self.port, self.path = host, port, path
        self.url = f"opc.tcp://{host}:{port}/{path}"
        self._types = {name: vt for _, name, vt in self.spec}
        self._nodes: dict[str, Any] = {}
        self._last: dict[str, Any] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._server: Server | None = None
        self._ready = threading.Event()
        self._stop: asyncio.Event | None = None
        self._thread: threading.Thread | None = None
        self._pending = None
        self.error: str | None = None
        self.writes = 0

    def start(self, timeout: float = 20.0) -> None:
        self._thread = threading.Thread(target=lambda: asyncio.run(self._main()), name="opcua", daemon=True)
        self._thread.start()
        if not self._ready.wait(timeout) or self.error:
            raise RuntimeError(f"OPC UA server did not start: {self.error or 'timeout'}")

    def stop(self) -> None:
        if self._loop and self._stop:
            self._loop.call_soon_threadsafe(self._stop.set)
        if self._thread:
            self._thread.join(5)

    async def _main(self) -> None:
        try:
            self._loop, self._stop = asyncio.get_running_loop(), asyncio.Event()
            srv = Server()
            await srv.init()
            srv.set_endpoint(self.url)
            srv.set_server_name("virtual-smart-factory")
            srv.set_security_policy([ua.SecurityPolicyType.NoSecurity])
            idx = await srv.register_namespace(NS)
            root = await srv.nodes.objects.add_object(idx, "SortingLine")
            folders: dict[str, Any] = {}
            for folder, name, vt in self.spec:
                if folder not in folders:
                    folders[folder] = await root.add_object(idx, folder)
                init = _variant(vt, "" if vt == "str" else 0)
                self._nodes[name] = await folders[folder].add_variable(idx, name, init.Value, varianttype=VT[vt])
            self._server = srv
            async with srv:
                self._ready.set()
                await self._stop.wait()
        except Exception as e:  # noqa: BLE001
            self.error = f"{type(e).__name__}: {e}"
            self._ready.set()

    # ---- called from the telemetry thread --------------------------------------------------------
    def update(self, values: dict[str, Any]) -> None:
        """Write the values that changed since the last call. Never blocks: if the server loop is still busy, try again next time."""
        if not self._loop or self.error:
            return
        if self._pending is not None and not self._pending.done():
            return
        changes = {}
        for name, v in values.items():
            if name in self._nodes and self._last.get(name, object()) != v:
                changes[name] = v
        if not changes:
            return
        self._last.update(changes)
        self._pending = asyncio.run_coroutine_threadsafe(self._write(changes), self._loop)

    async def _write(self, changes: dict[str, Any]) -> None:
        for name, v in changes.items():
            await self._nodes[name].write_value(ua.DataValue(_variant(self._types[name], v)))
        self.writes += len(changes)

    def status(self) -> dict:
        clients = 0
        try:
            clients = len(self._server.iserver.isession.get_sessions()) if self._server else 0  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            try:
                clients = len(self._server.bserver._server._channels) if self._server else 0  # type: ignore[attr-defined]
            except Exception:  # noqa: BLE001
                clients = -1
        return {"url": self.url, "nodes": len(self._nodes), "writes": self.writes, "clients": clients, "error": self.error}
