# virtual-smart-factory

A PLC-in-the-loop sorting line you can run and break on a laptop. **A real [OpenPLC Runtime v4](https://github.com/Autonomy-Logic/openplc-runtime) runs IEC 61131-3 Structured Text as a Modbus master** against a Python plant model, with a 3D browser HMI on top. Sorting, supervision and fault handling live in the PLC program, not in Python.

![Demo: RESET, START, a batch gets sorted, a stuck photo-eye trips FAULT, then recovery](docs/img/demo.gif)

*Recorded from the real run (OpenPLC, headless Chrome): RESET, START, sort 12 items, inject a stuck photo-eye, FAULT + alarm, clear, RESET, START.*

> A software simulation. It makes no claim of real-time determinism or functional-safety certification.

**Full technical report with every design decision and figure: [docs/REPORT.md](docs/REPORT.md).**

![Scorecard of verification results](docs/img/scorecard.png)

## What it demonstrates

- **PLC logic against a real runtime.** Belt-encoder item tracking in a 16-slot queue, two diverters, start/stop/E-stop latching, a comms watchdog, stall and photo-eye supervision, a fault-code state machine. The ST source is in [plc/sorting_line.st](plc/sorting_line.st).
- **Industrial protocol plumbing.** OpenPLC polls the plant over Modbus TCP; the single I/O map is [plc/tags.yaml](plc/tags.yaml).
- **Fault injection and alarms.** Stuck photo-eye, belt stall and link loss, with an alarm board and OEE on the HMI.
- **Telemetry and analytics.** The line is published over OPC UA and MQTT, stored in a SQLite historian, and watched by a small explainable anomaly detector that catches a worn drive the PLC cannot see.
- **Evidence instead of claims.** Every phase has a scripted check whose results are committed as JSON in [docs/](docs/).

## How it works

![Architecture](docs/img/architecture.png)

The PLC program is a state machine with latched E-stop and fault states, plus product tracking by belt-encoder travel (not by time), so a stopped belt or a fault cannot desynchronise it:

![PLC state machine](docs/img/state-machine.png)

![Product tracking along the belt](docs/img/line-geometry.png)

## Measured results

| What | Result |
|---|---|
| Closed loop, 100 items on the real PLC | 12/12 checks, PLC counters equal ground truth, worst scan lag 16.6 ms |
| Browser-driven HMI check (P2) | 28/28 |
| Browser-driven fault / alarm / OEE check (P3) | 21/21 |
| Telemetry and anomaly check (P4), real PLC, OPC UA + MQTT clients | 37/37 |
| Slow belt the PLC cannot see (P4) | detector flags it 5.3 s after injection; the PLC stays in RUN |
| Fault detection latency from click | stuck photo-eye 1.11 s, belt stall 1.98 s, link loss: belt stopped 0.54 s |
| **Bug found by the tests:** 300 ms diverter pulse at minimum item pitch | 19/60 mis-sorted; with a 150 ms pulse, 0/60 (guarded by `tests/test_timing.py`) |
| E-stop mid-push, 22 trials | detection, not rescue: all 14 un-pushed items were counted in `missed_divert`, 0 silent losses |

**The bug the tests found.** At minimum item pitch a 300 ms diverter pulse left zero clearance to the next item, so it was sometimes pushed too. Measured on the real PLC, 60 items:

![Pitch clearance](docs/img/pitch-clearance.png)

![Mis-sorted items before and after the fix](docs/img/pitch-confusion.png)

**Faults are detected and reported, with latency measured end to end:**

![Fault detection latency](docs/img/chart-latency.png)

**E-stop in the middle of a diverter pulse** cannot be rescued (the item is out of the arm's reach), but it is never silent:

![E-stop sweep](docs/img/chart-estop.png)

**The HMI** shows the live PLC image, alarms and OEE:

![HMI screenshots](docs/img/hmi-gallery.png)

Limits are documented, not hidden: no exit sensor (a blind entry sensor is not detected), faults were injected on an empty belt, OEE uses a self-defined rated rate. See [docs/REPORT.md](docs/REPORT.md#14-known-limits), [docs/P2.md](docs/P2.md) and [docs/P3.md](docs/P3.md).

## Status

| Phase | Scope | State |
|---|---|---|
| **P0** | OpenPLC v4 + Modbus loop proven end to end | **Done** ([docs/P0.md](docs/P0.md)) |
| **P1** | Plant simulator + PLC closed loop, 100 items sorted correctly | **Done** ([docs/P1.md](docs/P1.md)) |
| **P2** | Three.js 3D view + browser HMI over FastAPI/WebSocket | **Done** ([docs/P2.md](docs/P2.md)) |
| **P3** | Fault injection, alarms, OEE, E-stop accounting | **Done** ([docs/P3.md](docs/P3.md)) |
| **P4** | OPC UA + MQTT telemetry, SQLite historian, anomaly detection | **Done** ([docs/P4.md](docs/P4.md)) |

Design and decisions: [docs/DESIGN.md](docs/DESIGN.md).

## Signal path

![Modbus I/O map between the plant and the PLC](docs/img/io-map.png)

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

The demo GIF is regenerated with `python3 tools/record_demo.py ...` (same arguments, needs ffmpeg).

P3 adds a fault-injection card, an alarm list and OEE to the same HMI; checks: `python3 tools/p3_verify.py ...` and `python3 tools/estop_probe.py ...` (same arguments as `p2_verify.py`). Details in [docs/P3.md](docs/P3.md).

## Telemetry, historian and anomaly detection (P4)

```bash
pip install -r requirements.txt
python3 -m server --runtime-dir ./openplc-runtime --strucpp-dir ./STruCpp --telemetry   # OPC UA :4840, embedded MQTT :1883, data/history.db
python3 tools/p4_verify.py --runtime-dir ./openplc-runtime --strucpp-dir ./STruCpp       # 37 checks against the real PLC
```

![History of the verification run: a slow belt the PLC cannot see](docs/img/p4-history.png)

OPC UA nodes are read-only, MQTT topics live under `vsf/line1/`, and the HMI gets a Telemetry card. What it detects, how, and what it cannot do (validated on simulated data only): [docs/P4.md](docs/P4.md).

## Layout

```
plc/      ST programs, tags.yaml (the single I/O map) and the generated Modbus master config
plant/    Physical model of the sorting line (pure Python, no networking)
bridge/   Modbus TCP slave, tag-map loader, plant <-> register link (only code that speaks Modbus on the plant side)
server/   FastAPI app: real-time plant host, WebSocket stream, fault injection, alarm board, OEE, optional managed OpenPLC start-up
          telemetry/: OPC UA, MQTT, SQLite historian and anomaly detection (P4, off unless asked for)
web/      Vite + Three.js 3D view and HMI panel (source only; `npm run build` produces web/dist)
tools/    ST -> STruC++ -> program.zip bundler, runtime control, P0-P4 verification, minimum-pitch and E-stop probes, demo recorder, figure generator
tests/    Unit tests (plant physics, tag map, ST/tag-map consistency, server layer, timing guard)
docs/     Technical report (REPORT.md), design, P0-P4 findings, machine-readable evidence, figures (img/), graphviz sources (diagrams/)
```

## License

MIT
