# virtual-smart-factory

PLC-in-the-loop virtual factory simulation.

A real [OpenPLC Runtime v4](https://github.com/Autonomy-Logic/openplc-runtime) executes IEC 61131-3 Structured Text and controls a software-simulated production line over Modbus TCP. The control decisions live in the PLC program, not in Python.

> This is a software simulation. It makes no claim of real-time determinism or functional-safety certification.

## Status

| Phase | Scope | State |
|---|---|---|
| **P0** | OpenPLC v4 + Modbus loop proven end to end | **Done** (13/13 checks, see [docs/P0.md](docs/P0.md)) |
| P1 | Plant simulator + PLC closed loop, 100 items sorted correctly | Planned |
| P2 | Three.js 3D view + HMI | Planned |
| P3 | Alarms, OEE, Docker, reproducible start | Planned |
| P4 | SCADA / MES / analytics extensions | Planned |

Design and decisions: [docs/DESIGN.md](docs/DESIGN.md).

## Architecture

```
Plant simulator (Python)  --registers-->  Modbus TCP slave (bridge/)
                                                  ^
                                                  | polled / written by
                                          OpenPLC Runtime v4  (ST program, 20 ms task)
```

OpenPLC acts as the Modbus **master**: it polls field inputs from the plant and writes outputs back, the way a PLC talks to remote I/O.

## Reproduce P0

Needs Linux (OpenPLC v4 native install), Node 22, Python 3.11+. Versions are pinned in [docs/P0.md](docs/P0.md).

```bash
pip install -r requirements.txt
git clone https://github.com/Autonomy-Logic/openplc-runtime && git -C openplc-runtime checkout fe0ccceb95406c3ad35ad9aa6490966b8cd09be7
(cd openplc-runtime && sudo ./install.sh --native deps venvs compile)
git clone https://github.com/Autonomy-Logic/STruCpp && git -C STruCpp checkout 5bc4bc3ff6e1fae24abfcec039225a9782b1412a
(cd STruCpp && npm ci && npm run build)
sudo python3 tools/p0_verify.py --runtime-dir ./openplc-runtime --strucpp-dir ./STruCpp
```

Results are written to `docs/p0-evidence.json`.

## Layout

```
plc/      Structured Text program and Modbus master device config
bridge/   Modbus TCP slave exposing the plant register table (only module that speaks Modbus on the plant side)
tools/    ST -> STruC++ -> program.zip bundler, end-to-end verification
docs/     Design, P0 findings, machine-readable evidence
```

## License

MIT
