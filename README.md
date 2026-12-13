# virtual-smart-factory

PLC-in-the-loop virtual factory simulation.

A real [OpenPLC Runtime v4](https://github.com/Autonomy-Logic/openplc-runtime) executes IEC 61131-3 Structured Text and controls a software-simulated production line over Modbus TCP. The control decisions live in the PLC program, not in Python.

> This is a software simulation. It makes no claim of real-time determinism or functional-safety certification.

## Status

| Phase | Scope | State |
|---|---|---|
| **P0** | OpenPLC v4 + Modbus loop proven end to end | **Done** (13/13 checks, see [docs/P0.md](docs/P0.md)) |
| **P1** | Plant simulator + PLC closed loop, 100 items sorted correctly | **Done** (12/12 closed-loop checks, 14 unit tests, see [docs/P1.md](docs/P1.md)) |
| P2 | Three.js 3D view + HMI | Planned |
| P3 | Alarms, OEE, Docker, reproducible start | Planned |
| P4 | SCADA / MES / analytics extensions | Planned |

Design and decisions: [docs/DESIGN.md](docs/DESIGN.md).

## Architecture

```
Plant model (plant/)  <->  PlcLink + register table  <->  Modbus TCP slave (bridge/)
                                                                  ^
                                                                  | polled / written by
                                                       OpenPLC Runtime v4  (ST program, 20 ms task)
```

OpenPLC acts as the Modbus **master**: it polls field inputs from the plant and writes outputs back, the way a PLC talks to remote I/O.

## Run the tests

```bash
pip install -r requirements.txt -r requirements-dev.txt && python3 -m pytest -q
```

These unit tests need no PLC runtime.

## Reproduce P0 and P1

Needs Linux (OpenPLC v4 native install), Node 22, Python 3.11+. Versions are pinned in [docs/P0.md](docs/P0.md).

```bash
pip install -r requirements.txt
git clone https://github.com/Autonomy-Logic/openplc-runtime && git -C openplc-runtime checkout fe0ccceb95406c3ad35ad9aa6490966b8cd09be7
(cd openplc-runtime && sudo ./install.sh --native deps venvs compile)
git clone https://github.com/Autonomy-Logic/STruCpp && git -C STruCpp checkout 5bc4bc3ff6e1fae24abfcec039225a9782b1412a
(cd STruCpp && npm ci && npm run build)
sudo python3 tools/p0_verify.py --runtime-dir ./openplc-runtime --strucpp-dir ./STruCpp
sudo python3 tools/p1_verify.py --runtime-dir ./openplc-runtime --strucpp-dir ./STruCpp
```

Results are written to `docs/p0-evidence.json` and `docs/p1-evidence.json`. The P1 run sorts 100 items in real time (about 2.5 minutes).

## Layout

```
plc/      ST programs, tags.yaml (the single I/O map) and the generated Modbus master config
plant/    Physical model of the sorting line (pure Python, no networking)
bridge/   Modbus TCP slave, tag-map loader, plant <-> register link (only code that speaks Modbus on the plant side)
tools/    ST -> STruC++ -> program.zip bundler, runtime control, P0 / P1 verification
tests/    Unit tests (plant physics, tag map, ST/tag-map consistency)
docs/     Design, P0 and P1 findings, machine-readable evidence
```

## License

MIT
