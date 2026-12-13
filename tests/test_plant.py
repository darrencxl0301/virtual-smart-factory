from collections import Counter

import pytest

from plant.model import ENCODER_WRAP, PlantConfig, PlantModel, build_feed

DT = 0.005


def run(p: PlantModel, seconds: float) -> None:
    for _ in range(round(seconds / DT)):
        p.step(DT)


def test_belt_only_moves_when_commanded_and_respects_accel():
    p = PlantModel()
    run(p, 0.5)
    assert p.speed == 0 and p.travel_mm == 0
    p.io_in({"conv_run": True})
    run(p, 0.1)
    assert 0 < p.speed < p.cfg.belt_speed          # still accelerating (0.5 m/s needs 0.25 s at 2 m/s^2)
    run(p, 0.5)
    assert p.speed == pytest.approx(p.cfg.belt_speed)
    p.io_in({"conv_run": False})
    run(p, 0.5)
    assert p.speed == 0


def test_photo_eye_and_type_bits_follow_item_through_the_beam():
    p = PlantModel()
    p.feed.extend(["B"])
    p.feed_enabled = True
    p.io_in({"conv_run": True})
    seen = []
    for _ in range(round(2.0 / DT)):
        p.step(DT)
        o = p.io_out()
        if o["pe_entry"]:
            seen.append((o["type_b"], o["type_defect"]))
    assert seen and all(s == (True, False) for s in seen)
    beam_time = len(seen) * DT
    assert beam_time == pytest.approx(p.cfg.item_len / p.cfg.belt_speed, abs=0.06)   # ~0.2 s blocked
    assert p.io_out()["pe_entry"] is False


def test_encoder_counts_millimetres_and_wraps():
    p = PlantModel()
    p.io_in({"conv_run": True})
    run(p, 1.0)
    assert p.encoder == int(p.travel_mm) and 400 < p.encoder < 520
    p.travel_mm = ENCODER_WRAP - 10
    run(p, 0.1)
    assert p.encoder < 100            # wrapped


def test_diverter_pushes_only_while_extended_and_in_reach():
    p = PlantModel()
    p.feed.extend(["A"])
    p.feed_enabled = True
    p.io_in({"conv_run": True})
    # let the item travel past diverter B with the arm retracted: it must NOT be pushed
    run(p, 6.0)        # 2.6 m of belt at 0.5 m/s = 5.2 s
    assert p.bins["B"] == Counter() and p.bins["A"] == Counter({"A": 1})

    q = PlantModel()
    q.feed.extend(["A"])
    q.feed_enabled = True
    q.io_in({"conv_run": True})
    while not q.items or q.items[0].pos - q.cfg.item_len / 2 < q.cfg.div_b_x - 0.02:
        q.step(DT)
    q.io_in({"divert_b": True})
    run(q, 0.3)
    assert q.bins["B"] == Counter({"A": 1}) and not q.items        # physics pushes whatever is there


def test_arm_extended_with_nothing_in_reach_does_nothing():
    p = PlantModel()
    p.io_in({"divert_b": True, "divert_rej": True})
    run(p, 0.5)
    assert all(not c for c in p.bins.values())


def test_infeed_respects_interval_and_gap_and_feed_gate():
    p = PlantModel()
    p.feed.extend(["A", "A", "A"])
    run(p, 2.0)
    assert not p.spawned                                            # feed gate closed
    p.feed_enabled = True
    p.io_in({"conv_run": True})
    run(p, 6.0)
    assert len(p.spawned) == 3
    # belt stopped: no second item may be dropped on top of the first
    q = PlantModel()
    q.feed.extend(["A", "A"])
    q.feed_enabled = True
    run(q, 3.0)
    assert len(q.spawned) == 1


def test_feed_builder_is_exact_and_seeded():
    f = build_feed(100, seed=1)
    assert Counter(f) == Counter({"A": 50, "B": 30, "DEFECT": 20})
    assert f == build_feed(100, seed=1) and f != build_feed(100, seed=2)


def test_expected_bins_logic():
    p = PlantModel(PlantConfig(spawn_interval=0.3))
    p.feed.extend(["A", "B", "DEFECT"])
    p.spawned = [(1, "A"), (2, "B"), (3, "DEFECT")]
    assert p.expected_bins() == {"A": Counter({"A": 1}), "B": Counter({"B": 1}), "REJ": Counter({"DEFECT": 1})}
