"""Server layer tests. No PLC runtime: the test plays the PLC by writing the coil / holding-register areas directly."""
import time

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from server.app import apply_command, create_app, origin_allowed
from server.sim import Simulation


def wait_for(pred, timeout=3.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if pred():
            return True
        time.sleep(0.005)
    return False


@pytest.fixture
def sim():
    s = Simulation(serve_modbus=False)
    s.start()
    yield s
    s.stop()


def plc_write(sim: Simulation, **vals):
    """Pretend to be the PLC: write coils / holding registers by tag name."""
    by = sim.tags.by_name()
    for k, v in vals.items():
        t = by[k]
        sim.table._write("co" if t.area == "co" else "hr", t.index, [v])


def test_start_and_reset_are_momentary_and_stop_is_normally_closed(sim):
    sim.press("start")
    assert sim.plant.start_pb is True
    assert wait_for(lambda: sim.plant.start_pb is False)
    sim.press("stop")
    assert sim.plant.stop_nc is False                    # pressed = contact opens
    assert wait_for(lambda: sim.plant.stop_nc is True)
    with pytest.raises(ValueError):
        sim.press("launch")


def test_estop_latches_open_until_released(sim):
    sim.estop(True)
    time.sleep(0.1)
    assert sim.plant.estop_nc is False and sim.snapshot()["panel"]["estop_nc"] is False
    sim.estop(False)
    assert sim.plant.estop_nc is True


def test_snapshot_exposes_every_tag_and_plc_state_names(sim):
    s = sim.snapshot()
    assert set(s["io"]) == {t.name for t in sim.tags.tags}
    assert s["plc"]["state"] == "IDLE"
    assert set(s) >= {"items", "arms", "lamps", "panel", "bins", "feed", "events", "diag", "belt"}
    plc_write(sim, state_word=3)
    assert wait_for(lambda: sim.snapshot()["plc"]["state"] == "ESTOP")


def test_belt_follows_plc_coil_and_items_fall_into_bin_a_with_an_event(sim):
    sim.plant.cfg.belt_speed = 6.0                       # fast belt so the test needs ~1 s, physics unchanged
    plc_write(sim, conv_run=1)
    sim.reload(2, seed=1)
    sim.infeed(True)
    assert wait_for(lambda: sim.snapshot()["feed"]["spawned"] == 2, 5)
    assert wait_for(lambda: len(sim.snapshot()["events"]) >= 1, 8)
    ev = sim.snapshot()["events"][0]
    assert ev["bin"] == "A" and ev["kind"] in ("A", "B", "DEFECT") and ev["seq"] == 1
    assert sim.snapshot()["belt"]["travel_mm"] > 0


def test_diverter_command_pushes_item_and_reports_it(sim):
    sim.plant.cfg.belt_speed = 1.0
    plc_write(sim, conv_run=1)
    sim.reload(1, seed=1)
    sim.infeed(True)
    assert wait_for(lambda: sim.snapshot()["items"], 3)
    # hold the B diverter extended: whatever passes the B position is pushed off
    plc_write(sim, divert_b=1)
    assert wait_for(lambda: sim.snapshot()["events"], 8)
    assert sim.snapshot()["events"][0]["bin"] == "B"


def test_reload_clears_belt_bins_and_queues_batch(sim):
    sim.plant.bins["A"]["A"] = 5
    sim.reload(7, seed=3)
    s = sim.snapshot()
    assert s["bins"] == {"A": {}, "B": {}, "REJ": {}} and s["feed"]["remaining"] == 7 and s["feed"]["spawned"] == 0


def test_endless_mode_refills_the_feed(sim):
    sim.reload(1, seed=1)
    sim.set_endless(True)
    sim.infeed(True)
    assert wait_for(lambda: sim.snapshot()["feed"]["remaining"] >= 10, 3)


def test_apply_command_validates_input(sim):
    assert apply_command(sim, {"cmd": "press", "button": "start"}) is None
    assert apply_command(sim, {"cmd": "press", "button": "nope"}) is not None
    assert apply_command(sim, {"cmd": "estop", "engaged": "yes"}) is not None
    assert apply_command(sim, {"cmd": "reload", "n": "abc"}) is not None
    assert apply_command(sim, {"cmd": "rm -rf"}) is not None


def test_origin_policy():
    assert origin_allowed(None, "127.0.0.1:8000")
    assert origin_allowed("http://127.0.0.1:8000", "127.0.0.1:8000")
    assert origin_allowed("http://localhost:5173", "127.0.0.1:8000")
    assert not origin_allowed("https://evil.example", "127.0.0.1:8000")


def test_websocket_streams_state_and_accepts_commands():
    with TestClient(create_app(serve_modbus=False)) as c:
        with c.websocket_connect("/ws") as ws:
            assert ws.receive_json()["type"] == "config"
            first = ws.receive_json()
            assert first["type"] == "state" and first["plc"]["state"] == "IDLE"
            ws.send_json({"cmd": "estop", "engaged": True})
            for _ in range(60):
                m = ws.receive_json()
                if m["type"] == "state" and m["panel"]["estop_nc"] is False:
                    break
            else:
                pytest.fail("e-stop command never reflected in the stream")
            ws.send_json({"cmd": "bogus"})
            for _ in range(10):
                m = ws.receive_json()
                if m["type"] == "error":
                    break
            else:
                pytest.fail("no error message for a bad command")
        assert c.get("/api/health").json()["ok"] is True


def test_websocket_rejects_foreign_origin():
    with TestClient(create_app(serve_modbus=False)) as c:
        with pytest.raises(WebSocketDisconnect):
            with c.websocket_connect("/ws", headers={"origin": "https://evil.example"}) as ws:
                ws.receive_json()
