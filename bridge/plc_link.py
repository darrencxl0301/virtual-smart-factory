"""Glue between the plant model and the Modbus register table, driven entirely by plc/tags.yaml.

Call `exchange()` every plant tick: sensors go out to the discrete-input / input-register areas the PLC
polls, and whatever the PLC wrote into the coil / holding-register areas is applied back to the plant.
"""
from __future__ import annotations

from .register_server import RegisterTable
from .tags import TagMap


class PlcLink:
    def __init__(self, table: RegisterTable, plant, tags: TagMap) -> None:
        self.table, self.plant, self.tags = table, plant, tags

    def exchange(self) -> None:
        out = self.plant.io_out()
        for t in self.tags.tags:
            if t.direction != "plant_to_plc":
                continue
            if t.area == "di":
                self.table.set_di(t.index, bool(out[t.name]))
            else:  # "ir"
                self.table.set_ir(t.index, int(out[t.name]))
        self.plant.io_in({t.name: (self.table.get_coil(t.index) if t.area == "co" else self.table.get_hr(t.index))
                          for t in self.tags.tags if t.direction == "plc_to_plant"})
