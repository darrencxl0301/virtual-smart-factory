#!/usr/bin/env python3
"""Generate the OpenPLC Modbus master config from plc/tags.yaml.  Usage: python3 tools/gen_master_conf.py plc/sorting_line.master.json"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from bridge import tags  # noqa: E402

out = Path(sys.argv[1] if len(sys.argv) > 1 else "plc/sorting_line.master.json")
out.write_text(json.dumps(tags.master_config(tags.load()), indent=2) + "\n")
print(f"wrote {out}")
