import time

import pytest

from plant.model import PlantModel
from server.ops import AlarmBoard, Oee
from server.sim import Simulation


def test_alarm_stays_listed_until_cleared_and_acknowledged():
    b = AlarmBoard()
    b.evaluate({"estop"}, 0)
    [a] = b.snapshot()
    assert a["key"] == "estop" and a["active"] and not a["acked"]
    b.ack(a["id"])
    assert b.snapshot()[0]["acked"] and b.snapshot()[0]["active"]      # acked but condition still true: stays
    b.evaluate(set(), 0)
    assert b.snapshot() == [] and b.history[-1]["key"] == "estop"      # now cleared AND acked: gone to history


def test_cleared_but_unacknowledged_alarm_remains():
    b = AlarmBoard()
    b.evaluate({"fault_jam"}, 0)
    b.evaluate(set(), 0)
    [a] = b.snapshot()
    assert a["active"] is False and a["acked"] is False
    b.ack(None)
    assert b.snapshot() == []


def test_condition_does_not_raise_duplicates_and_returns_as_new_alarm():
    b = AlarmBoard()
    for _ in range(5):
        b.evaluate({"link_lost"}, 0)
    assert len(b.snapshot()) == 1
    b.evaluate(set(), 0); b.ack(None); b.evaluate({"link_lost"}, 0)
    assert len(b.snapshot()) == 1 and b.snapshot()[0]["id"] == 2


def test_missed_divert_counter_increase_raises_one_event_alarm_with_count():
    b = AlarmBoard()
    b.evaluate(set(), 0)
    b.evaluate(set(), 1)
    b.evaluate(set(), 3)
    [a] = b.snapshot()
    assert a["key"] == "missed_divert" and a["count"] == 3 and a["active"] is False
    b.ack(a["id"])
    assert b.snapshot() == []


def test_missed_counter_wraparound_is_handled():
    b = AlarmBoard()
    b.evaluate(set(), 0xFFFF)          # first sight of a big number is a "delta" from 0 ... then wraps
    b.ack(None)
    b.evaluate(set(), 1)               # 0xFFFF -> 1 is +2
    assert b.snapshot()[0]["count"] == 2


def test_oee_formulas():
    o = Oee(rated_cycle_s=0.9)
    bins = {"A": {"A": 6}, "B": {"B": 3, "A": 1}, "REJ": {"DEFECT": 2}}      # 12 done, 9 good, one mis-sort
    assert o.snapshot(bins)["oee"] is None                                      # nothing planned yet
    o.update(1.0, running=False, work=True)
    assert o.planned_s == 0                                                     # clock starts at the first RUN with work
    for _ in range(100):
        o.update(0.1, running=True, work=True)                                  # 10 s running
    for _ in range(50):
        o.update(0.1, running=False, work=True)                                 # 5 s stopped with work waiting
    for _ in range(50):
        o.update(0.1, running=False, work=False)                                # no work: not planned time
    s = o.snapshot(bins)
    assert s["planned_s"] == pytest.approx(15.0) and s["run_s"] == pytest.approx(10.0)
    assert s["availability"] == pytest.approx(10 / 15, abs=1e-4)
    assert s["performance"] == pytest.approx(min(1, 12 * 0.9 / 10), abs=1e-4)   # 1.08 -> capped at 1
    assert s["quality"] == pytest.approx(9 / 12, abs=1e-4)
    assert s["oee"] == pytest.approx(10 / 15 * 1.0 * 9 / 12, abs=1e-3)


@pytest.fixture
def sim():
    s = Simulation(serve_modbus=False)
    s.start()
    yield s
    s.stop()


def wait_for(pred, timeout=3.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if pred():
            return True
        time.sleep(0.005)
    return False


def test_stuck_photo_eye_reads_blocked_and_stalled_belt_does_not_move():
    p = PlantModel()
    assert p.io_out()["pe_entry"] is False
    p.faults["pe_blocked"] = True
    assert p.io_out()["pe_entry"] is True and p.io_out()["type_b"] is False
    p.cmd["conv_run"] = True
    p.faults["belt_stall"] = True
    for _ in range(100):
        p.step(0.01)
    assert p.speed == 0 and p.travel_mm == 0
    p.faults["belt_stall"] = False
    for _ in range(100):
        p.step(0.01)
    assert p.speed > 0.4


def test_heartbeat_changes_every_tick_and_limit_switches_follow_the_arms():
    p = PlantModel()
    a = p.io_out()["heartbeat"]
    p.step(0.01)
    assert p.io_out()["heartbeat"] == a + 1
    p.cmd["divert_b"] = True
    for _ in range(10):
        p.step(0.01)
    assert p.io_out()["arm_b_ext"] == 1 and p.io_out()["arm_rej_ext"] == 0


def test_drive_watchdog_drops_outputs_when_the_master_goes_quiet(sim):
    class Quiet:                                        # a Modbus server that has not heard from the master
        active, last_request, connections, paused = 1, 0.0, 1, False
        def start(self): pass
        def stop(self): pass
    sim.server = Quiet()
    sim.table._write("co", sim.tags.by_name()["conv_run"].index, [True])
    assert wait_for(lambda: sim.link_ok is False)
    time.sleep(0.1)
    assert sim.plant.cmd["conv_run"] is False and sim.plant.speed == 0
    sim.server.last_request = time.monotonic() + 100    # master is back
    sim.server.last_request = time.monotonic()
    assert wait_for(lambda: sim.plant.cmd["conv_run"] is True)


def test_set_fault_validates_and_reports(sim):
    sim.set_fault("pe_blocked", True)
    sim.set_fault("comms_loss", True)
    f = sim.snapshot()["faults"]
    assert f == {"pe_blocked": True, "belt_stall": False, "belt_slow": False, "comms_loss": True}
    with pytest.raises(ValueError):
        sim.set_fault("gremlins", True)


def test_alarm_appears_in_snapshot_when_plc_reports_fault_code(sim):
    by = sim.tags.by_name()
    sim.table._write("hr", by["state_word"].index, [2])
    sim.table._write("hr", by["fault_code"].index, [2])
    assert wait_for(lambda: any(a["key"] == "fault_stall" for a in sim.snapshot()["alarms"]))
    sim.table._write("hr", by["missed_divert"].index, [1])
    assert wait_for(lambda: any(a["key"] == "missed_divert" for a in sim.snapshot()["alarms"]))
