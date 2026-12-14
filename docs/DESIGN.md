# Design

## Positioning

Not a 3D factory demo: a virtual automated production line in which a **real PLC runtime makes the control decisions**. The point is to demonstrate PLC programming, industrial communication, control logic, software engineering and automated testing.

This is a software simulation. No functional-safety certification is claimed.

## Architecture and module rules

```
Browser (Three.js + React: 3D, HMI, monitoring)
      ^ WebSocket / REST
FastAPI (alarms, OEE, SQLite history)
      ^
Plant simulator ---- register table ---- Modbus slave (bridge/) <---- OpenPLC Runtime v4 (ST)
```

- `plant/` simulates physics only. It has no networking.
- `bridge/` is the only module that speaks Modbus on the plant side.
- The PLC decides. Python does not replace PLC logic.
- FastAPI presents and manages data. It does not take over control.

## Signal path (verified in P0)

OpenPLC is the Modbus **master** and polls the plant (**slave**) for inputs, then writes outputs back. This matches real remote-I/O practice and gives true `%IX` inputs. Fallback if it ever fails: bridge writes sensors into `%MW` registers. That mailbox is a simulated input and must not be described as equal to a hardware input module. Details and the address map: [P0.md](P0.md).

## Timing

20 ms scan and 20 ms plant step are **targets**, not guarantees. Cycle time and latency are measured and reported, and the project makes no real-time claim for Docker or Windows.

## State machine

| State | Meaning |
|---|---|
| IDLE | Standby |
| RUN | Normal production |
| FAULT | Equipment fault, latched until reset |
| ESTOP | Highest priority, enterable from any state |

After E-stop release the line never restarts by itself: an explicit reset, then a start, are required.

## v0.1 scope

Conveyor start/stop and speed, product detection and type, three-way sorting, ST state machine, TON jam detection, interlocks, latched E-stop, three fault injections (sensor stuck, motor jam, comms loss), OEE, web HMI.

**Product tracking:** after a product is detected, its position is tracked (or counted from encoder pulses) so the diverter fires at the right place.

Out of scope for v0.1: MES, AI, MQTT, cloud.

## OEE definition

```
OEE = A x P x Q
A = Operating time / Planned production time
P = (Ideal cycle time x Total count) / Operating time
Q = Good count / Total count
```

## Phases

| Phase | Task | Acceptance |
|---|---|---|
| P0 | OpenPLC + Modbus | Read and write a real PLC runtime (done) |
| P1 | Plant + PLC closed loop | 100 items sorted correctly, automated test (done, see [P1.md](P1.md)) |
| P2 | Three.js + HMI | Live view and control in the browser |
| P3 | Alarm + OEE + Docker | Reproducible start on a clean machine |
| P4 | MES / SCADA / analytics | Extension modules reusing the same tags |

## Repository layout

```
plc/  bridge/  plant/  api/  web/  analytics/  tests/  docs/  tools/
```

Present so far: `plc/`, `plant/`, `bridge/`, `tests/`, `tools/`, `docs/`.
