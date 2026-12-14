"""Load and validate plc/tags.yaml, and derive the OpenPLC Modbus-master device config from it."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_TAGS = ROOT / "plc" / "tags.yaml"

# area -> (function code used by the PLC master, IEC letter pair, is_bit)
_AREA = {
    "di": {"fc": 2, "iec": "IX", "bit": True, "plant_to_plc": True},
    "ir": {"fc": 4, "iec": "IW", "bit": False, "plant_to_plc": True},
    "co": {"fc": 15, "iec": "QX", "bit": True, "plant_to_plc": False},
    "hr": {"fc": 16, "iec": "QW", "bit": False, "plant_to_plc": False},
}
_IEC_RE = re.compile(r"^%([IQ])([XW])(\d+)(?:\.(\d))?$")
_BASE_BYTE = 100  # %IX100.0 / %QX100.0 / %IW100 / %QW100 : OpenPLC's slave-device I/O range


@dataclass(frozen=True)
class Tag:
    name: str
    area: str
    index: int
    iec: str
    direction: str

    @property
    def is_bit(self) -> bool:
        return _AREA[self.area]["bit"]


@dataclass(frozen=True)
class TagMap:
    unit_id: int
    port: int
    cycle_ms: int
    tags: tuple[Tag, ...]

    def by_name(self) -> dict[str, Tag]:
        return {t.name: t for t in self.tags}

    def area_tags(self, area: str) -> list[Tag]:
        return sorted((t for t in self.tags if t.area == area), key=lambda t: t.index)


def expected_iec(area: str, index: int) -> str:
    spec = _AREA[area]
    if spec["bit"]:
        return f"%{spec['iec']}{_BASE_BYTE + index // 8}.{index % 8}"
    return f"%{spec['iec']}{_BASE_BYTE + index}"


def load(path: Path = DEFAULT_TAGS) -> TagMap:
    raw = yaml.safe_load(Path(path).read_text())
    tags = tuple(Tag(t["name"], t["area"], t["index"], t["iec"], t["dir"]) for t in raw["tags"])
    tm = TagMap(raw["unit_id"], raw["port"], raw["cycle_ms"], tags)
    validate(tm)
    return tm


def validate(tm: TagMap) -> None:
    names = [t.name for t in tm.tags]
    if len(set(names)) != len(names):
        raise ValueError("duplicate tag names")
    for area, spec in _AREA.items():
        ts = tm.area_tags(area)
        if [t.index for t in ts] != list(range(len(ts))):
            raise ValueError(f"area {area}: indices must be contiguous from 0, got {[t.index for t in ts]}")
        if spec["bit"] and len(ts) > 8:
            raise ValueError(f"area {area}: more than 8 bits would spill into the next IEC byte; extend the map generator first")
        for t in ts:
            want_dir = "plant_to_plc" if spec["plant_to_plc"] else "plc_to_plant"
            if t.direction != want_dir:
                raise ValueError(f"{t.name}: area {area} must be {want_dir}")
            if not _IEC_RE.match(t.iec) or t.iec != expected_iec(area, t.index):
                raise ValueError(f"{t.name}: iec {t.iec!r} != expected {expected_iec(area, t.index)!r}")


def master_config(tm: TagMap, host: str = "127.0.0.1") -> list[dict]:
    """OpenPLC runtime v4 Modbus master device list (one slave = the plant, one io_point per area)."""
    points = []
    for area in ("di", "ir", "co", "hr"):
        ts = tm.area_tags(area)
        if ts:
            points.append({"fc": _AREA[area]["fc"], "offset": "0", "iec_location": ts[0].iec,
                           "len": len(ts), "cycle_time_ms": tm.cycle_ms})
    return [{"name": "plant", "protocol": "MODBUS", "config": {
        "type": "SLAVE", "transport": "tcp", "host": host, "port": tm.port, "slave_id": tm.unit_id,
        "timeout_ms": 500, "reconnect": True, "io_points": points}}]


def located_vars_in_st(st_text: str) -> dict[str, str]:
    """Map variable name -> IEC location for every `name AT %XXn.n : TYPE;` declaration in ST source."""
    pat = re.compile(r"^\s*([A-Za-z_]\w*)\s+AT\s+(%[IQM][XBWDL]\d+(?:\.\d)?)\s*:", re.M)
    return {m.group(1): m.group(2) for m in pat.finditer(st_text)}


if __name__ == "__main__":
    print(json.dumps(master_config(load()), indent=2))
