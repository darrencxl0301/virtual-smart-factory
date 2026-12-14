"""Guards the timing assumptions the sorting program makes about the plant (found the hard way, see docs/P2.md)."""
import re
from pathlib import Path

from plant.model import PlantConfig

ST = (Path(__file__).resolve().parent.parent / "plc" / "sorting_line.st").read_text()


def pulse_ms(name: str) -> int:
    m = re.search(rf"{name}\(IN := \w+, PT := T#(\d+)ms\)", ST)
    assert m, f"no TP call for {name} in the ST program"
    return int(m.group(1))


def test_diverter_pulse_cannot_catch_the_next_item_at_minimum_pitch():
    """The next item is `pitch` behind the one being pushed. While the arm is still extended it must not yet
    have reached the arm's reach window (+/- div_window around the diverter)."""
    c = PlantConfig()
    pitch = c.item_len + c.min_gap                   # closest two items can ever be placed
    for name in ("pulse_b", "pulse_rej"):
        travel = c.belt_speed * pulse_ms(name) / 1000.0
        margin = pitch - c.div_window - travel       # distance still to go when the arm lets go
        assert margin >= 0.05, f"{name}: only {margin * 1000:.0f} mm clearance to the next item at minimum pitch"


def test_pulse_is_long_enough_for_the_arm_to_reach_the_item():
    """The arm needs arm_time to extend, and the target leaves the reach window div_window / speed after the pulse starts."""
    c = PlantConfig()
    leave_s = c.div_window / c.belt_speed
    for name in ("pulse_b", "pulse_rej"):
        t = pulse_ms(name) / 1000.0
        assert t > c.arm_time, f"{name} shorter than the arm travel time"
        assert c.arm_time + 0.06 < leave_s, "arm + PLC/Modbus latency budget must fit inside the reach window"
