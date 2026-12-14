# virtual-smart-factory

PLC-in-the-loop virtual factory simulation.

A real [OpenPLC Runtime v4](https://github.com/Autonomy-Logic/openplc-runtime) executes IEC 61131-3 Structured Text and controls a software-simulated production line over Modbus TCP. The control decisions live in the PLC program, not in Python.

> This is a software simulation. It makes no claim of real-time determinism or functional-safety certification.

## Status

| Phase | Scope | State |
|---|---|---|
| **P0** | OpenPLC v4 + Modbus loop proven end to end | **Done** (13/13 checks, see [docs/P0.md](docs/P0.md)) |
| **P1** | Plant simulator + PLC closed loop, 100 items sorted correctly | **Done** (12/12 closed-loop checks, 14 unit tests, see [docs/P1.md](docs/P1.md)) |
| **P2** | Three.js 3D view + browser HMI over FastAPI/WebSocket | **Done** (28/28 browser-driven checks, see [docs/P2.md](docs/P2.md)); also fixed a PLC diverter-timing bug found by it |
| **P3** | Fault injection, alarms, OEE, E-stop accounting | **Done** (21/21 browser-driven checks + 22 E-stop trials, see [docs/P3.md](docs/P3.md)) |
| P4 | Docker one-command start (needs a machine with Docker to verify); SCADA / MES / analytics extensions | Planned |

Design and decisions: [docs/DESIGN.md](docs/DESIGN.md).

![HMI with the 3D sorting line driven by a real OpenPLC runtime](docs/img/p2-hmi-running.png)

*Screenshot from the browser-driven verification run: every number on the right comes from the live PLC image.*

## Architecture

```
Browser: Three.js 3D view + HMI  <-- WebSocket -->  FastAPI server (server/)
                                                          |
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

## Run the 3D HMI (P2)

```bash
(cd web && npm ci && npm run build)
python3 -m server --runtime-dir ./openplc-runtime --strucpp-dir ./STruCpp     # open http://127.0.0.1:8000
python3 tools/p2_verify.py --runtime-dir ./openplc-runtime --strucpp-dir ./STruCpp   # browser-driven end-to-end check (needs Chrome + playwright)
```

The PLC boots in ESTOP on purpose: click RESET, then START, then switch the infeed on. Details in [docs/P2.md](docs/P2.md).

P3 adds a fault-injection card, an alarm list and OEE to the same HMI; checks: `python3 tools/p3_verify.py ...` and `python3 tools/estop_probe.py ...` (same arguments as `p2_verify.py`). Details in [docs/P3.md](docs/P3.md).

## Layout

```
plc/      ST programs, tags.yaml (the single I/O map) and the generated Modbus master config
plant/    Physical model of the sorting line (pure Python, no networking)
bridge/   Modbus TCP slave, tag-map loader, plant <-> register link (only code that speaks Modbus on the plant side)
server/   FastAPI app: real-time plant host, WebSocket stream, fault injection, alarm board, OEE, optional managed OpenPLC start-up
web/      Vite + Three.js 3D view and HMI panel (source only; `npm run build` produces web/dist)
tools/    ST -> STruC++ -> program.zip bundler, runtime control, P0-P3 verification, minimum-pitch and E-stop probes
tests/    Unit tests (plant physics, tag map, ST/tag-map consistency, server layer, timing guard)
docs/     Design, P0 / P1 / P2 findings, machine-readable evidence, screenshots
```

## License

MIT
