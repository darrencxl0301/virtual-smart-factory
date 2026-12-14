"""P4 tests: anomaly detectors, historian, OPC UA, MQTT, and the whole telemetry thread on a PLC-less simulation."""
import asyncio
import json
import socket
import threading
import time

import pytest

from server.sim import Simulation
from server.telemetry import Telemetry
from server.telemetry.anomaly import AnomalyEngine, RepeatedFaults, RobustBaseline, ZDetector
from server.telemetry.historian import Historian


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_for(pred, timeout=5.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if pred():
            return True
        time.sleep(0.02)
    return False


def sample(ts, speed=0.5, state="RUN", scan=100.0, link=True, run=True):
    return {"ts": ts, "state": state, "conv_run": run, "belt_speed": speed, "scan_rate": scan, "link_ok": link}


# ---- anomaly ---------------------------------------------------------------------------------------
def test_baseline_learns_then_scores_and_floors_sigma():
    b = RobustBaseline(n_cal=5, rel_floor=0.02)
    assert [b.observe(0.5) for _ in range(5)] == [None] * 5            # learning
    assert b.median == 0.5 and b.sigma == pytest.approx(0.01)          # MAD is 0, so the floor (2 % of median) applies
    assert b.observe(0.5) == 0.0
    assert b.observe(0.3) == pytest.approx(-20.0)


def test_baseline_is_robust_to_an_outlier_in_the_calibration_set():
    b = RobustBaseline(n_cal=7, rel_floor=0.0)
    for v in (0.50, 0.51, 0.49, 0.50, 5.0, 0.50, 0.51):
        b.observe(v)
    assert b.median == pytest.approx(0.50)                             # the mean would have been ~1.1
    assert b.sigma < 0.05


def test_detector_needs_confirmation_and_clears_with_hysteresis():
    d = ZDetector("x", "anomaly_x", "X", RobustBaseline(3, 0.02), window=2, confirm=3)
    t = 0.0
    def feed(v, n=2):
        nonlocal t
        out = []
        for _ in range(n):
            t += 0.1
            e = d.feed(v, t)
            out.append(e) if e else None
        return out
    for _ in range(3):
        feed(0.5)
    assert d.state == "normal"
    assert feed(0.3) == [] and feed(0.3) == []                         # two windows over the limit: not yet
    assert d.state == "normal"
    [ev] = feed(0.3)                                                   # third in a row
    assert ev["state"] == "raised" and ev["z"] <= -6 and ev["baseline"] == 0.5 and d.state == "anomaly"
    feed(0.5); feed(0.5)
    assert d.state == "anomaly"                                        # two good windows are not enough
    [ev] = feed(0.5)
    assert ev["state"] == "cleared" and d.state == "normal"


def test_single_spike_window_does_not_raise():
    d = ZDetector("x", "k", "X", RobustBaseline(3, 0.02), window=1, confirm=3)
    for i in range(3):
        d.feed(0.5, i)
    for i, v in enumerate((0.1, 0.5, 0.1, 0.5, 0.1)):
        assert d.feed(v, 10 + i) is None
    assert d.state == "normal"


def test_repeated_faults_rule():
    r = RepeatedFaults(count=3, window_s=300)
    events = []
    t = 0.0
    for _ in range(3):
        for st in ("RUN", "FAULT", "IDLE"):
            t += 10
            e = r.feed(st, t)
            events.append(e) if e else None
    assert [e["state"] for e in events] == ["raised"] and r.active
    t += 400                                                            # the faults age out of the window
    e = r.feed("RUN", t)
    assert e and e["state"] == "cleared"


def test_fault_while_staying_in_fault_counts_once():
    r = RepeatedFaults(count=2, window_s=60)
    for i, st in enumerate(["RUN", "FAULT", "FAULT", "FAULT", "FAULT"]):
        r.feed(st, i)
    assert len(r.entries) == 1


def test_engine_ignores_acceleration_and_stopped_belt():
    eng = AnomalyEngine(10)
    t = 0.0
    for i in range(600):                                               # 60 s of healthy running, learns the baseline
        t += 0.1
        eng.update(sample(t, speed=0.5, scan=100 + (i % 3)))
    assert eng.speed.baseline.calibrated
    for _ in range(50):                                                # belt stops: no data, no verdict
        t += 0.1
        eng.update(sample(t, speed=0.0, state="IDLE", run=False))
    assert eng.speed.state == "normal"
    for i in range(30):                                                # restart: acceleration 0..0.5 is within the settle time
        t += 0.1
        eng.update(sample(t, speed=min(0.5, i * 0.05)))
    assert eng.speed.state == "normal"


def test_engine_detects_slow_belt_and_recovers():
    eng = AnomalyEngine(10)
    t, events = 0.0, []
    def run(n, speed):
        nonlocal t
        for _ in range(n):
            t += 0.1
            events.extend(eng.update(sample(t, speed=speed)))
    run(600, 0.5)
    assert eng.active == frozenset()
    run(120, 0.3)                                                      # 40 % slower
    assert "anomaly_speed" in eng.active
    [raised] = [e for e in events if e["state"] == "raised"]
    assert raised["detector"] == "belt_speed" and raised["z"] < -6 and raised["value"] == pytest.approx(0.3, abs=0.01)
    run(200, 0.5)
    assert eng.active == frozenset() and events[-1]["state"] == "cleared"


def test_engine_scan_rate_drift_and_link_gap():
    eng = AnomalyEngine(10)
    t = 0.0
    for i in range(1000):
        t += 0.1
        eng.update(sample(t, scan=100.0 + (i % 5)))
    for _ in range(300):
        t += 0.1
        eng.update(sample(t, scan=60.0))
    assert "anomaly_scan" in eng.active
    eng2 = AnomalyEngine(10)
    for _ in range(100):
        t += 0.1
        eng2.update(sample(t, link=False, scan=0.0))
    assert not eng2.scan.baseline.calibrated                           # a dead link teaches nothing


# ---- historian -------------------------------------------------------------------------------------
def hs(ts, speed=0.5, state="RUN"):
    return {"ts": ts, "t": ts, "state": state, "fault_code": 0, "belt_speed": speed, "encoder": 1, "scan_rate": 100.0, "lag_ms": 1.0,
            "on_belt": 2, "total_in": 3, "missed": 0, "link_ok": True}


def test_historian_roundtrip_downsample_and_events(tmp_path):
    h = Historian(tmp_path / "h.db", flush_s=0.05)
    h.start()
    now = time.time()
    for i in range(200):
        h.add_sample(hs(now - 20 + i * 0.1, speed=0.5 if i < 100 else 0.25))
    h.add_event(now - 5, "state", "FAULT", {"to": "FAULT"})
    h.add_event(now - 4, "anomaly", "anomaly_speed", {"state": "raised"})
    h.flush()
    r = h.history("belt_speed", seconds=30, points=10)
    assert 1 < len(r["points"]) <= 10 and sum(p["n"] for p in r["points"]) == 200
    assert r["points"][0]["avg"] == pytest.approx(0.5) and r["points"][-1]["avg"] == pytest.approx(0.25)
    assert [e["kind"] for e in h.events()] == ["anomaly", "state"]       # newest first
    assert [e["key"] for e in h.events(kind="state")] == ["FAULT"]
    assert h.events(since=now - 4.5)[0]["detail"]["state"] == "raised"
    st = h.stats()
    assert st["samples"] == 200 and st["events"] == 2 and st["dropped"] == 0
    h.stop()


def test_historian_rejects_unknown_signal_and_sql_injection(tmp_path):
    h = Historian(tmp_path / "h.db")
    with pytest.raises(ValueError):
        h.history("belt_speed; DROP TABLE samples")
    with pytest.raises(ValueError):
        h.history("ts")


def test_historian_queue_full_drops_instead_of_blocking(tmp_path):
    h = Historian(tmp_path / "h.db")
    h._q = __import__("queue").Queue(maxsize=3)                          # writer not started
    t0 = time.time()
    for i in range(20):
        h.add_sample(hs(i))
    assert h.dropped == 17 and time.time() - t0 < 0.5


def test_historian_prunes_old_rows(tmp_path):
    h = Historian(tmp_path / "h.db", retention_h=1, flush_s=0.05)
    h.start()
    now = time.time()
    h.add_sample(hs(now - 7200))
    h.add_sample(hs(now - 10))
    h.flush()
    assert h.stats()["samples"] == 1
    h.stop()


# ---- OPC UA ----------------------------------------------------------------------------------------
def test_opcua_publishes_and_is_read_only():
    from asyncua import Client, ua
    from server.telemetry.opcua_pub import OpcUaPublisher
    sim = Simulation(serve_modbus=False)
    port = free_port()
    pub = OpcUaPublisher(sim.tags, port=port)
    pub.start()
    try:
        tag = next(t.name for t in sim.tags.tags if t.direction == "plant_to_plc")
        pub.update({"State": "RUN", "BeltSpeed": 0.5, "FaultCode": 0, "LinkOk": True, tag: 1, "NoSuchNode": 7})
        assert wait_for(lambda: pub.writes >= 5)                         # unknown names are ignored, not an error

        async def client():
            async with Client(pub.url) as c:
                idx = await c.get_namespace_index("urn:virtual-smart-factory")
                line = await c.nodes.objects.get_child([f"{idx}:SortingLine"])
                st = await line.get_child([f"{idx}:Status", f"{idx}:State"])
                sp = await line.get_child([f"{idx}:Status", f"{idx}:BeltSpeed"])
                vals = (await st.read_value(), await sp.read_value())
                try:
                    await sp.write_value(9.9)
                    refused = None
                except ua.UaStatusCodeError as e:
                    refused = e.code
                return vals, refused, await sp.read_value()
        vals, refused, after = asyncio.run(client())
        assert vals == ("RUN", 0.5) and after == 0.5
        assert refused == ua.StatusCodes.BadNotWritable
    finally:
        pub.stop()


# ---- MQTT ------------------------------------------------------------------------------------------
def test_mqtt_embedded_broker_roundtrip_retained_and_will():
    import paho.mqtt.client as mqtt
    from server.telemetry.mqtt_pub import MqttPublisher
    port = free_port()
    pub = MqttPublisher("127.0.0.1", port, "vsf/test", embedded=True)
    pub.start()
    try:
        assert wait_for(lambda: pub.connected)
        pub.publish("state", {"state": "RUN"}, qos=1, retain=True)
        time.sleep(0.5)
        got = {}
        c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        c.on_message = lambda cl, u, m: got.__setitem__(m.topic, m.payload.decode())
        c.connect("127.0.0.1", port)
        c.subscribe("vsf/test/#", qos=1)
        c.loop_start()
        assert wait_for(lambda: "vsf/test/state" in got and "vsf/test/status" in got)    # a late subscriber gets the retained messages
        c.loop_stop()
        assert json.loads(got["vsf/test/state"]) == {"state": "RUN"} and got["vsf/test/status"] == "online"
    finally:
        pub.stop()


# ---- the whole thread -----------------------------------------------------------------------------
@pytest.fixture
def tele(tmp_path):
    sim = Simulation(serve_modbus=False)
    sim.start()
    t = Telemetry(sim, history_db=tmp_path / "t.db", opcua_port=free_port(), mqtt="embedded", mqtt_port=free_port())
    t.start()
    yield sim, t
    t.stop()
    sim.stop()


def test_telemetry_end_to_end_events_and_alarms(tele):
    import paho.mqtt.client as mqtt
    sim, t = tele
    got = []
    c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    c.on_message = lambda cl, u, m: got.append((m.topic, json.loads(m.payload.decode()) if m.payload[:1] in b"{[" else m.payload.decode()))
    c.connect("127.0.0.1", t.mqtt.port)
    c.subscribe("vsf/line1/#", qos=1)
    c.loop_start()
    assert wait_for(lambda: t.samples > 5)
    sim.estop(True)                                                     # no PLC in this test: the alarm board still sees E-stop only via the PLC state
    sim.table._write("hr", sim.tags.by_name()["state_word"].index, [3])
    assert wait_for(lambda: any(tp == "vsf/line1/state" and p["state"] == "ESTOP" for tp, p in got))
    sim.ack(None)
    t.hist.flush()
    kinds = {(e["kind"], e["key"]) for e in t.hist.events(limit=100)}
    assert ("state", "ESTOP") in kinds and ("alarm", "estop") in kinds
    assert any(tp == "vsf/line1/events/alarm" and p["transition"] == "raised" for tp, p in got)
    assert any(tp == "vsf/line1/telemetry" for tp, p in got)
    c.loop_stop()
    assert t.errors == {}
    st = sim.snapshot()["telemetry"]
    assert st["history"]["rows"] > 0 and st["mqtt"]["connected"] and st["opcua"]["nodes"] > 30


def test_anomaly_alarm_reaches_the_alarm_board(tmp_path):
    sim = Simulation(serve_modbus=False)
    t = Telemetry(sim, history_db=tmp_path / "a.db")
    assert sim.telemetry is t
    sim.anomaly_keys = frozenset({"anomaly_speed"})
    sim._supervise()
    [a] = sim.alarms.snapshot()
    assert a["key"] == "anomaly_speed" and a["severity"] == "medium" and a["active"]
    sim.anomaly_keys = frozenset()
    sim._supervise()
    assert sim.alarms.snapshot()[0]["active"] is False                   # cleared but still waiting for the operator's ack


def test_a_failing_sink_does_not_stop_the_others(tele):
    sim, t = tele
    t.opcua.update = lambda v: (_ for _ in ()).throw(RuntimeError("boom"))
    n = t.hist.stats()["samples"]
    assert wait_for(lambda: t.errors.get("opcua", 0) >= 2)
    t.hist.flush()
    assert t.hist.stats()["samples"] > n and "boom" in t.last_error


def test_belt_slow_fault_slows_the_belt_and_is_listed(tele):
    sim, t = tele
    sim.table._write("co", sim.tags.by_name()["conv_run"].index, [1])
    sim.set_fault("belt_slow", True)
    assert wait_for(lambda: abs(sim.plant.speed - 0.5 * sim.plant.cfg.slow_factor) < 0.02, 6)
    assert sim.snapshot()["faults"]["belt_slow"] is True
    sim.set_fault("belt_slow", False)
