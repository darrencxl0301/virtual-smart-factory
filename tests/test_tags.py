from pathlib import Path

import pytest
import yaml

from bridge import tags
from bridge.plc_link import PlcLink
from bridge.register_server import RegisterTable
from plant.model import PlantModel

ROOT = Path(__file__).resolve().parent.parent


def test_tag_map_loads_and_validates():
    tm = tags.load()
    assert tm.port == 5021 and tm.cycle_ms == 20
    assert {t.name for t in tm.area_tags("di")} >= {"start_pb", "estop_nc", "pe_entry", "type_b", "type_defect"}


def test_master_config_blocks_are_contiguous_and_match_tags():
    cfg = tags.master_config(tags.load())
    pts = {p["fc"]: p for p in cfg[0]["config"]["io_points"]}
    assert pts[2]["iec_location"] == "%IX100.0" and pts[2]["len"] == 7
    assert pts[4]["iec_location"] == "%IW100" and pts[4]["len"] == 1
    assert pts[15]["iec_location"] == "%QX100.0" and pts[15]["len"] == 6
    assert pts[16]["iec_location"] == "%QW100" and pts[16]["len"] == 5
    assert all("len" in p and "length" not in p for p in pts.values())   # runtime v4 reads `len`


def test_committed_master_json_is_up_to_date():
    import json
    committed = json.loads((ROOT / "plc" / "sorting_line.master.json").read_text())
    assert committed == tags.master_config(tags.load())


def test_validation_rejects_wrong_iec_address(tmp_path):
    raw = yaml.safe_load((ROOT / "plc" / "tags.yaml").read_text())
    raw["tags"][0]["iec"] = "%IX100.5"
    bad = tmp_path / "t.yaml"
    bad.write_text(yaml.safe_dump(raw))
    with pytest.raises(ValueError):
        tags.load(bad)


def test_st_located_variables_match_tag_map():
    """The ST program and the tag map must agree on every name and IEC location."""
    st = (ROOT / "plc" / "sorting_line.st").read_text()
    in_st = tags.located_vars_in_st(st)
    in_map = {t.name: t.iec for t in tags.load().tags}
    assert in_st == in_map


def test_plc_link_moves_sensors_out_and_commands_in():
    tm = tags.load()
    table, plant = RegisterTable(), PlantModel()
    link = PlcLink(table, plant, tm)
    plant.start_pb = True
    plant.travel_mm = 1234
    link.exchange()
    by = tm.by_name()
    assert table.di[by["start_pb"].index] is True and table.ir[by["encoder"].index] == 1234
    table._write("co", by["conv_run"].index, [True])
    table._write("hr", by["state_word"].index, [1])
    link.exchange()
    assert plant.cmd["conv_run"] is True and plant.plc_status["state_word"] == 1
