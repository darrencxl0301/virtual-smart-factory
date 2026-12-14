#!/usr/bin/env python3
"""Build the OpenPLC Runtime v4 upload bundle (program.zip) from Structured Text.

Mirrors the Editor's composeRuntimeV4Bundle contract: STruC++ output at the zip root,
strucpp runtime headers under strucpp_runtime/include/, defines.h with PROGRAM_MD5,
an empty c_blocks.h stub, and conf/modbus_master.json (which auto-enables the plugin).
"""
import argparse
import hashlib
import os
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path


def build(st: Path, master_conf: Path | None, out: Path, strucpp_dir: Path) -> dict:
    cli = strucpp_dir / "dist" / "node" / "index.js"
    headers = strucpp_dir / "src" / "runtime" / "include"
    for p in (cli, headers, st):
        if not p.exists():
            raise SystemExit(f"missing: {p}")
    md5 = hashlib.md5(st.read_bytes()).hexdigest()
    with tempfile.TemporaryDirectory() as tmp:
        gen_dir = Path(tmp) / "gen"
        script = Path(__file__).resolve().parent / "strucpp_compile.mjs"
        r = subprocess.run(["node", str(script), str(strucpp_dir), str(st), str(gen_dir), md5], capture_output=True, text=True)
        if r.returncode != 0:
            raise SystemExit(f"STruC++ compile failed:\n{r.stderr}")
        out.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
            z.write(st, "program.st")
            for f in sorted(gen_dir.iterdir()):  # generated*.cpp/.hpp, generated_debug.cpp, debug-map.json
                z.write(f, f.name)
            z.writestr("defines.h", f'#pragma once\n// Program MD5\n#define PROGRAM_MD5 "{md5}"\n')
            z.writestr("c_blocks.h", "// Empty file\n")
            for h in sorted(headers.rglob("*")):
                if h.is_file():
                    z.write(h, f"strucpp_runtime/include/{h.relative_to(headers).as_posix()}")
            if master_conf:
                z.write(master_conf, "conf/modbus_master.json")
    return {"zip": str(out), "md5": md5, "bytes": out.stat().st_size}


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--st", type=Path, default=Path("plc/conveyor.st"))
    ap.add_argument("--master-conf", type=Path, default=Path("plc/modbus_master.json"))
    ap.add_argument("--out", type=Path, default=Path("build/program.zip"))
    ap.add_argument("--strucpp-dir", type=Path, default=Path(os.environ["STRUCPP_DIR"]) if "STRUCPP_DIR" in os.environ else None, required="STRUCPP_DIR" not in os.environ)
    a = ap.parse_args()
    print(build(a.st, a.master_conf, a.out, a.strucpp_dir))
