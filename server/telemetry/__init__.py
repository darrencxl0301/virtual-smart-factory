"""Telemetry layer: an observer of the simulation that feeds OPC UA, MQTT, the historian and the anomaly detectors.

It runs in its own thread at 10 Hz, takes one consistent sample from the simulation (a short lock hold), and fans it out.
It never writes to the plant or the PLC. The only thing it hands back is ``sim.anomaly_keys``, which the alarm board shows.
A failing sink is counted and reported, and never stops the others or the simulation.
"""
from __future__ import annotations

import threading
import time
from pathlib import Path

from .anomaly import AnomalyEngine
from .historian import Historian

SAMPLE_HZ = 10.0
TELEMETRY_EVERY = 5                      # MQTT telemetry topic: every 5th sample = 2 Hz
CORRECT = {("A", "A"), ("B", "B"), ("DEFECT", "REJ")}


def _clean(v):
    return None if isinstance(v, float) and v != v else v


class Telemetry:
    def __init__(self, sim, history_db: str | Path | None = None, opcua_port: int | None = None, mqtt: str | None = None,
                 mqtt_port: int = 1883, topic_prefix: str = "vsf/line1", host: str = "127.0.0.1") -> None:
        self.sim = sim
        self.host = host
        self.engine = AnomalyEngine(SAMPLE_HZ)
        self.hist = Historian(history_db) if history_db else None
        self.opcua = None
        if opcua_port:
            from .opcua_pub import OpcUaPublisher
            self.opcua = OpcUaPublisher(sim.tags, host=host, port=opcua_port)
        self.mqtt = None
        if mqtt:
            from .mqtt_pub import MqttPublisher, parse_url
            if mqtt == "embedded":
                self.mqtt = MqttPublisher(host, mqtt_port, topic_prefix, embedded=True)
            else:
                h, p = parse_url(mqtt)
                self.mqtt = MqttPublisher(h, p, topic_prefix, embedded=False)
        self.errors: dict[str, int] = {}
        self.last_error: str | None = None
        self.samples = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._seq = 0
        self._prev_state: tuple | None = None
        self._prev_prod: tuple | None = None
        self._alarm_seen: dict[int, tuple] = {}      # id -> (key, cleared, acked, base)
        self._tick_ms = 0.0
        sim.telemetry = self

    # ---- lifecycle -------------------------------------------------------------------------------
    def start(self) -> None:
        if self.hist:
            self.hist.start()
        if self.opcua:
            self.opcua.start()
        if self.mqtt:
            self.mqtt.start()
        self._thread = threading.Thread(target=self._run, name="telemetry", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(3)
        for part in (self.mqtt, self.opcua, self.hist):
            if part:
                try:
                    part.stop()
                except Exception:  # noqa: BLE001
                    pass
        self.sim.anomaly_keys = frozenset()

    def reset_anomaly(self) -> None:
        self.engine.reset()
        self.sim.anomaly_keys = frozenset()

    def _run(self) -> None:
        nxt = time.perf_counter()
        while not self._stop.is_set():
            t0 = time.perf_counter()
            try:
                self._tick()
            except Exception as e:  # noqa: BLE001
                self._fail("tick", e)
            self._tick_ms = (time.perf_counter() - t0) * 1000
            nxt += 1.0 / SAMPLE_HZ
            if nxt < time.perf_counter() - 1.0:
                nxt = time.perf_counter()
            self._stop.wait(max(0.0, nxt - time.perf_counter()))

    def _fail(self, where: str, e: Exception) -> None:
        self.errors[where] = self.errors.get(where, 0) + 1
        self.last_error = f"{where}: {type(e).__name__}: {e}"

    def _guard(self, where: str, fn, *a) -> None:
        try:
            fn(*a)
        except Exception as e:  # noqa: BLE001
            self._fail(where, e)

    # ---- one sample ------------------------------------------------------------------------------
    def _tick(self) -> None:
        s = self.sim.telemetry_sample(self._seq)
        self.samples += 1
        if s["events"]:
            self._seq = max(self._seq, max(e["seq"] for e in s["events"]))
        events: list[tuple[str, str | None, dict]] = []          # (kind, key, detail) with s["ts"] as the time

        # state / fault transitions
        st = (s["state"], s["fault_code"])
        if self._prev_state is not None and st != self._prev_state:
            events.append(("state", s["state"], {"from": self._prev_state[0], "to": s["state"], "fault_code": s["fault_code"]}))
        self._prev_state = st

        # sorted items
        for e in s["events"]:
            events.append(("item", e["kind"], {"id": e["id"], "kind": e["kind"], "bin": e["bin"],
                                               "correct": (e["kind"], e["bin"]) in CORRECT}))

        # alarm transitions (an alarm leaves the live list once cleared AND acknowledged: report what was missed)
        live_ids = set()
        for a in s["alarms"]:
            live_ids.add(a["id"])
            seen = self._alarm_seen.get(a["id"], (None, False, False))[0:3]
            base = {"id": a["id"], "severity": a["severity"], "text": a["text"]}
            cur = (a["cleared"] is not None, a["acked"])
            if a["id"] not in self._alarm_seen:
                events.append(("alarm", a["key"], {**base, "transition": "raised"}))
                seen = (None, False, False)
            if cur[0] and not seen[1]:
                events.append(("alarm", a["key"], {**base, "transition": "cleared"}))
            if cur[1] and not seen[2]:
                events.append(("alarm", a["key"], {**base, "transition": "acknowledged"}))
            self._alarm_seen[a["id"]] = (a["key"], cur[0], cur[1], base)
        for gone in [i for i in self._alarm_seen if i not in live_ids]:
            key, was_cleared, was_acked, base = self._alarm_seen.pop(gone)
            if not was_cleared:
                events.append(("alarm", key, {**base, "transition": "cleared"}))
            if not was_acked:
                events.append(("alarm", key, {**base, "transition": "acknowledged"}))

        # anomaly detection
        anomalies = self.engine.update(s)
        self.sim.anomaly_keys = self.engine.active
        for a in anomalies:
            events.append(("anomaly", a["key"], a))

        # sinks
        if self.hist:
            self._guard("historian", self._to_hist, s, events)
        values = self._flat(s)
        if self.opcua:
            self._guard("opcua", self.opcua.update, values)
        if self.mqtt:
            self._guard("mqtt", self._to_mqtt, s, events, values)

    def _to_hist(self, s: dict, events: list) -> None:
        self.hist.add_sample(s)
        for kind, key, detail in events:
            self.hist.add_event(s["ts"], kind, key, detail)

    def _to_mqtt(self, s: dict, events: list, v: dict) -> None:
        m = self.mqtt
        st = (s["state"], s["fault_code"])
        if self.samples == 1 or any(k == "state" for k, _, _ in events):
            m.publish("state", {"ts": s["ts"], "state": s["state"], "fault_code": s["fault_code"]}, qos=1, retain=True)
        prod = (v["BinA"], v["BinB"], v["Reject"], v["MisSorted"], v["OEE"])
        if prod != self._prev_prod:
            self._prev_prod = prod
            o = s["oee"]
            m.publish("production", {"ts": s["ts"], "bins": s["bins"], "mis_sorted": v["MisSorted"], "oee": _clean(o["oee"]),
                                     "availability": _clean(o["availability"]), "performance": _clean(o["performance"]),
                                     "quality": _clean(o["quality"])}, qos=1, retain=True)
        if self.samples % TELEMETRY_EVERY == 0:
            m.publish("telemetry", {"ts": s["ts"], "state": s["state"], "fault_code": s["fault_code"], "belt_speed": s["belt_speed"],
                                    "scan_rate": s["scan_rate"], "lag_ms": s["lag_ms"], "on_belt": s["on_belt"],
                                    "link_ok": bool(s["link_ok"]), "io": s["io"]})
        for kind, key, detail in events:
            if kind in ("item", "alarm", "anomaly"):
                m.publish(f"events/{kind}", {"ts": s["ts"], "key": key, **detail}, qos=1)

    def _flat(self, s: dict) -> dict:
        bins, o = s["bins"], s["oee"]
        tot = {b: sum(c.values()) for b, c in bins.items()}
        total = sum(tot.values())
        mis = total - o["good"] - bins["REJ"].get("DEFECT", 0)
        alarms = s["alarms"]
        an = self.engine
        v = {"State": s["state"], "FaultCode": s["fault_code"], "Running": s["state"] == "RUN", "BeltSpeed": round(s["belt_speed"], 4),
             "ScanRate": s["scan_rate"], "PlantLagMs": s["lag_ms"], "LinkOk": bool(s["link_ok"]), "ItemsOnBelt": s["on_belt"],
             "Phase": s["phase"], "BinA": tot["A"], "BinB": tot["B"], "Reject": tot["REJ"], "Total": total, "MisSorted": max(0, mis),
             "Availability": _clean(o["availability"]), "Performance": _clean(o["performance"]), "Quality": _clean(o["quality"]),
             "OEE": _clean(o["oee"]), "ActiveCount": sum(1 for a in alarms if a["cleared"] is None),
             "UnacknowledgedCount": sum(1 for a in alarms if not a["acked"]), "AnomalyActive": bool(an.active),
             "AnomalyCount": an.raised_total, "BeltSpeedBaseline": an.speed.baseline.median, "BeltSpeedZ": an.speed.z,
             "ScanRateZ": an.scan.z}
        v.update(s["io"])
        return {k: v[k] for k in v}

    # ---- status for the HMI and /api ------------------------------------------------------------
    def status(self) -> dict:
        out = {"enabled": True, "samples": self.samples, "tick_ms": round(self._tick_ms, 2), "errors": dict(self.errors),
               "last_error": self.last_error, "anomaly": self.engine.status(), "opcua": None, "mqtt": None, "history": None}
        if self.opcua:
            out["opcua"] = self.opcua.status()
        if self.mqtt:
            out["mqtt"] = self.mqtt.status()
        if self.hist:
            out["history"] = {"path": Path(self.hist.path).name, "written": self.hist.written, "rows": self.hist.rows,
                              "dropped": self.hist.dropped, "queued": self.hist._q.qsize(), "error": self.hist.last_error}
        return out
