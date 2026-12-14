# Technical report: virtual-smart-factory

A PLC-in-the-loop sorting line. A real OpenPLC Runtime executes an IEC 61131-3 Structured Text program that sorts items on a simulated conveyor, supervises it, and survives injected faults. A browser HMI with a 3D view lets you operate and break it.

This report explains what each part does, which technology it uses, why it was designed that way, and how each claim was verified. Every number comes from a committed evidence file in [`docs/`](.) and the figures are regenerated from those files by [`tools/make_figures.py`](../tools/make_figures.py).

![Scorecard](img/scorecard.png)

**Contents**
1. [What it is and what it is not](#1-what-it-is-and-what-it-is-not)
2. [Architecture](#2-architecture)
3. [Technology stack](#3-technology-stack)
4. [Signal path and the I/O map](#4-signal-path-and-the-io-map)
5. [The PLC program](#5-the-plc-program)
6. [The plant model](#6-the-plant-model)
7. [The Modbus bridge](#7-the-modbus-bridge)
8. [The server: simulation host, alarms, OEE](#8-the-server-simulation-host-alarms-oee)
9. [The web front end](#9-the-web-front-end)
10. [Build toolchain](#10-build-toolchain)
11. [Verification strategy](#11-verification-strategy)
12. [Findings from testing](#12-findings-from-testing)
13. [Design decisions and trade-offs](#13-design-decisions-and-trade-offs)
14. [Known limits](#14-known-limits)
15. [Reproducing it](#15-reproducing-it)
16. [What this project demonstrates](#16-what-this-project-demonstrates)

---

## 1. What it is and what it is not

**What it is.** A virtual production line whose control decisions are made by a real PLC runtime, not by Python. The line takes items of three kinds (type A, type B, defect) from an infeed, detects and identifies each one at a photo-eye, and routes it to one of three bins: type A runs off the end of the belt, type B is pushed into bin B by diverter B, defects are pushed into the reject bin by the reject diverter.

**What it is not.** It makes no claim of hard real-time determinism, and no claim of functional-safety certification. The plant is a software simulation running on a non-real-time VM. The results show that the control *logic* is correct and that failures are detected and reported, not that timing is guaranteed.

**Why it exists.** To show PLC programming, industrial communication, control logic, fault handling and automated testing in one project that anyone can run and inspect. The design rule behind all of it: *the PLC decides, Python only simulates and presents.*

![HMI gallery](img/hmi-gallery.png)

---

## 2. Architecture

![Architecture](img/architecture.png)

Four layers, each with one job:

| Layer | Code | Responsibility | Must not |
|---|---|---|---|
| Browser | `web/` | 3D view, operator panel, alarm list, OEE card | decide anything, talk to the PLC |
| Server | `server/` | host the simulation in real time, stream state, fault injection, alarms, OEE, start the PLC | take over control |
| Plant side | `plant/`, `bridge/` | physics; register table and Modbus slave | `plant/` must not know about networking; only `bridge/` speaks Modbus |
| PLC | `plc/` + OpenPLC | all control logic | n/a |

**Threads in the server process.** One *plant loop* thread steps the physics every 10 ms against the wall clock. One *Modbus* thread runs an asyncio event loop serving OpenPLC's requests. The FastAPI event loop handles WebSocket clients. A *managed-runtime* thread builds and uploads the PLC program once at start-up. A single re-entrant lock protects the plant state shared between them.

**Data flow, one tick.** The plant loop steps physics, then `PlcLink.exchange()` copies sensor values into the Modbus register table and copies whatever the PLC wrote back into the plant's actuator inputs. OpenPLC polls the table every 20 ms over TCP, runs its scan, and writes outputs back. The browser receives a snapshot of all of it 30 times a second.

---

## 3. Technology stack

| Concern | Technology | Why this choice |
|---|---|---|
| PLC runtime | **OpenPLC Runtime v4.4.1** (pinned commit) | Open-source, maintained line (v3 is archived), runs real IEC 61131-3 and a Modbus master plugin |
| PLC language | **Structured Text** (IEC 61131-3) | The industry's text language for logic; uses `TON`, `TP`, `R_TRIG`, arrays, `FOR`, `CASE` |
| ST compiler | **STruC++ v1.0.0** (pinned commit) | v4.4.1 does not compile ST itself; it accepts a zip of STruC++ output |
| Field protocol | **Modbus TCP**, function codes 1-6, 15, 16 | Ubiquitous remote-I/O protocol; OpenPLC is the master, the plant is the slave, like a real remote I/O rack |
| Plant model | Pure **Python 3** (dataclasses, no dependencies) | Easy to unit test; physics kept separate from networking |
| Modbus slave | Hand-written **asyncio** server | The classic `pymodbus` datastore is deprecated in 3.16, and the plant needs direct in-process table access plus per-write timestamps for latency evidence |
| Server | **FastAPI**, **uvicorn**, WebSocket | Small, typed, first-class WebSocket support |
| 3D view | **Three.js** (r170) | Browser 3D without plugins |
| Front-end build | **Vite** | Fast dev server and a static production build |
| Telemetry (P4) | **asyncua** (OPC UA), **paho-mqtt** with an embedded **amqtt** broker, **SQLite** (WAL) | Standard industrial and IoT interfaces; all pure Python and installable with pip, so the demo needs no external broker or database |
| Tests | **pytest**, **Playwright** with headless Chrome | Unit tests for logic; real-browser tests drive the HMI end to end |
| Build glue | Python + Node scripts | `tools/build_bundle.py` produces the OpenPLC upload bundle |
| Figures | matplotlib, Graphviz, Pillow | Generated from the evidence JSON, reproducible |

---

## 4. Signal path and the I/O map

![I/O map](img/io-map.png)

**OpenPLC is the Modbus master.** It polls the plant for inputs and writes outputs back, exactly as a PLC talks to a remote I/O rack. That gives genuine `%IX` / `%IW` inputs rather than a simulated `%MW` mailbox, so the ST program reads sensors the way it would on real hardware.

Each 20 ms cycle OpenPLC issues four requests:

| Request | What | PLC location |
|---|---|---|
| FC2 read discrete inputs | 7 bits: buttons, E-stop loop, photo-eye, type sensor | `%IX100.0` to `.6` |
| FC4 read input registers | 4 words: encoder, heartbeat, two arm limit switches | `%IW100` to `103` |
| FC15 write coils | 6 bits: conveyor, lamps, two diverters | `%QX100.0` to `.5` |
| FC16 write holding registers | 7 words: state, scan count, counters, fault code | `%QW100` to `106` |

**Single source of truth.** [`plc/tags.yaml`](../plc/tags.yaml) lists every tag once (name, area, index, IEC address, direction). From it the project generates the OpenPLC master configuration (`tools/gen_master_conf.py`), drives the plant-to-register mapping (`bridge/plc_link.py`), and checks the ST file. [`tests/test_tags.py`](../tests/test_tags.py) fails if an `AT %...` variable in the ST program disagrees with the map, or if the committed master JSON is out of date. The PLC and the plant therefore cannot drift apart silently.

![Toolchain](img/toolchain.png)

**Normally-closed wiring.** STOP and E-STOP are wired normally-closed: the input is TRUE when healthy and goes FALSE when pressed *or when the wire breaks*. This is standard fail-safe practice and the simulation reproduces it.

**Boot is fail-safe.** On power-up the first scan sees all-zero inputs, so the NC E-stop loop reads open and the PLC latches ESTOP. An explicit RESET is required before the line can start. This is intended, and a check covers it.

---

## 5. The PLC program

Source: [`plc/sorting_line.st`](../plc/sorting_line.st), a 194-line ST program run by a 20 ms task. The scan order is: edge detection, supervision timers, state machine, product tracking, diverter pulses, arm confirmation, outputs.

### 5.1 State machine

![State machine](img/state-machine.png)

| State | Meaning | Leaves when |
|---|---|---|
| IDLE | standby | START edge with STOP healthy and no comms fault |
| RUN | conveyor on | STOP opens, a fault is detected, or E-stop |
| FAULT | latched, with a code | RESET edge and the heartbeat is alive |
| ESTOP | highest priority, from any state | E-stop released **and** RESET edge |

After an E-stop is released the line never restarts by itself: RESET, then START. START is ignored while ESTOP is latched.

### 5.2 Product tracking by belt travel, not time

![Line geometry](img/line-geometry.png)

When the entry photo-eye sees a leading edge, the PLC stores the item's kind (from the identification sensor) and the current **belt-encoder value** in a 16-slot queue. Each scan it computes the distance travelled since detection from the encoder:

```
dist = encoder - q_start[i]; if dist < 0 then dist := dist + 65536     (* 16-bit wrap *)
```

When an item has travelled 1150 mm (type B) or 1650 mm (defect) it fires that diverter's `TP` pulse (150 ms). Type A is never touched and runs off the end. A slot is freed once the item has travelled 2400 mm.

Because the key is belt travel rather than elapsed time, stopping the belt, a fault, or an E-stop cannot desynchronise the queue. A test stops the belt with items on it and resumes: every item still lands in the right bin.

### 5.3 Supervision

All of it is plain timers inside the 20 ms scan:

| Fault | PLC detects it by | Timer | Code |
|---|---|---|---|
| Plant link or plant dead | `heartbeat` (a tick counter from the plant) stops changing | 500 ms (`TON`) | 3 |
| Photo-eye stuck blocked | beam blocked while the conveyor runs | 800 ms (`TON`) | 1 |
| Belt stalled | conveyor commanded to run but the encoder does not move | 1500 ms (`TON`) | 2 |

Link loss also blocks START, and FAULT 3 cannot be reset while the heartbeat is still dead, so the line cannot be restarted onto a dead link.

### 5.4 E-stop during a diverter pulse

Diverter outputs are gated: `divert_b := pulse_b.Q AND estop_nc AND (state <> 3)`. If E-stop cuts a pulse before the arm's limit switch reports "fully out", nothing was pushed, so the PLC increments `missed_divert`. An item found already more than `REACH_MM` (40 mm) beyond its diverter when it is finally checked is counted the same way. The operator is told that an item may be in the wrong bin. The honest result of this feature is *detection, not rescue*; see [12.2](#122-e-stop-in-the-middle-of-a-pulse).

### 5.5 ST constructs used

Located variables (`AT %IX100.0`), `VAR CONSTANT`, `TON` and `TP` timers, `R_TRIG` edge detection, `ARRAY[0..15]`, `FOR` loops, `CASE`, `ELSIF`, type conversions (`UINT_TO_DINT`, `INT_TO_UINT`), and a `CONFIGURATION` / `RESOURCE` / `TASK` block with `INTERVAL := T#20ms`.

`plc/conveyor.st` is the earlier P0 probe program (conveyor start/stop, E-stop priority, jam detection) kept as the feasibility proof.

---

## 6. The plant model

Source: [`plant/model.py`](../plant/model.py), 179 lines, pure Python with no networking and no knowledge of the PLC.

| Parameter | Value |
|---|---|
| Belt length / speed / acceleration | 2.5 m / 0.5 m/s / 2.0 m/s² |
| Item length | 100 mm |
| Photo-eye, diverter B, reject diverter | x = 0.30 m, 1.40 m, 1.90 m |
| Diverter reach | ±100 mm around the diverter, measured from the item centre |
| Arm travel time | 60 ms |
| Infeed | one item every 0.9 s, with at least 150 mm of clear belt behind the previous item (minimum pitch 250 mm) |

**Design points**

- **Physics never classifies items.** An arm pushes *whatever is in front of it* while it is extended. A PLC mistake therefore shows up as a mis-sorted item in a bin instead of being hidden by the simulator. This is what made the bug in [12.1](#121-the-diverter-pulse-versus-item-pitch-bug) visible.
- **Ground truth is recorded.** Each spawned item is logged in infeed order, so tests know the right answer (`expected_bins()`, `sorting_correct()`). Batches are seeded, exactly proportioned (50 / 30 / 20 percent) and shuffled.
- **Belt dynamics.** First-order acceleration limit; the belt integrates speed into travel, and the encoder is travel in millimetres wrapped at 65536.
- **Sensors.** The photo-eye is TRUE while any item overlaps its beam; the type sensor bits are valid while the beam is blocked. The limit switches read 1 when an arm is at least 99 percent extended.
- **Fault hooks for the test bench.** `faults["pe_blocked"]` makes the photo-eye read blocked; `faults["belt_stall"]` forces belt speed to zero whatever the PLC commands. The PLC is not told; it has to notice.
- **Heartbeat.** A counter bumped every physics step and exposed as an input register.

---

## 7. The Modbus bridge

| File | Role |
|---|---|
| `bridge/register_server.py` | `RegisterTable` (coils, discrete inputs, holding and input registers; thread-safe; per-write timestamps) and an asyncio Modbus TCP slave for FC 1, 2, 3, 4, 5, 6, 15, 16 with proper exception responses |
| `bridge/tags.py` | Loads and validates `tags.yaml` (duplicate names, non-contiguous indices, wrong direction for an area, IEC address that does not match the area and index), derives the OpenPLC master configuration |
| `bridge/plc_link.py` | `exchange()`: plant sensors into the table, PLC outputs from the table into the plant, driven by the tag map |

**Why a hand-written slave.** The classic `pymodbus` datastore is deprecated in 3.16; the plant needs direct in-process access to its own tables; and every master write is timestamped (`write_log`) so that latencies can be measured as evidence. The protocol subset is small and covered by tests.

**Link-loss injection.** Setting `RegisterServer.paused` drops every connection and refuses new ones, which is what a cable pull looks like to the PLC.

---

## 8. The server: simulation host, alarms, OEE

### 8.1 Simulation host (`server/sim.py`)

- **Real-time loop.** Steps physics at 10 ms against the wall clock. If the host stalls for more than 0.5 s it re-anchors instead of replaying the stall as a burst of physics (a bug found during P1). Worst scheduling lag is measured and exposed.
- **Buttons are field devices.** START, STOP, RESET and E-STOP in the HMI write the plant's *input* side (a push-button wired to a PLC input). Momentary buttons are held for 200 ms, which is ten PLC scans. The PLC decides what happens.
- **Drive watchdog.** If no Modbus master has spoken for 1 s, the plant itself de-energises the belt and diverters. So a dead PLC link stops the belt without any PLC command, as a real drive's comms-loss timeout would.
- **Fault injection.** `pe_blocked`, `belt_stall`, `belt_slow` (a worn drive at 60 % speed that the PLC cannot detect, added in P4), `comms_loss` from the HMI.

### 8.2 WebSocket and REST (`server/app.py`)

`WS /ws` sends one `config` message, then a `state` snapshot at 30 Hz, and accepts JSON commands (`press`, `estop`, `infeed`, `endless`, `fault`, `ack`, `reload`, and `relearn` for the anomaly baseline). Commands are validated and bad ones get an `error` message back. `GET /api/state`, `/api/config`, `/api/health` are also available, and with telemetry on `/api/telemetry`, `/api/history` and `/api/events`. A WebSocket whose `Origin` is neither the server itself nor the Vite dev server is refused (close code 1008), so a web page on another site cannot drive the line.

### 8.3 Alarm board (`server/ops.py`)

A condition raises an alarm. The alarm stays listed until the condition is gone **and** an operator has acknowledged it, the usual alarm-management shape. A condition that returns raises a new alarm rather than reviving an old one.

| Alarm | Severity | Source |
|---|---|---|
| E-STOP active | high | PLC state |
| Photo-eye blocked (jam), belt stalled, plant link lost | high | PLC fault code 1, 2, 3 |
| PLC link lost: no Modbus traffic, drive watchdog tripped | high | server side |
| Diverter pulse cut by E-stop (with a count) | medium | increase of `missed_divert`, with 16-bit wrap handled |
| Anomaly: belt speed, PLC scan rate, repeated faults | medium | the telemetry layer's detectors (section 8.6) |

Alarms are ignored during PLC start-up phases, because the runtime briefly runs the previously cached program while the new one is being uploaded.

### 8.4 OEE

Per production run, on simulation time:

```
Availability = time the PLC was in RUN while there was work / planned time
Performance  = items completed x rated cycle (0.9 s) / RUN time, capped at 1
Quality      = (type A in bin A + type B in bin B) / items completed
OEE          = Availability x Performance x Quality
```

Correctly rejected defects are not good parts, and neither are mis-sorted items. The definitions are written down so they can be argued with.

![OEE](img/chart-oee.png)

### 8.5 Managed runtime (`server/managed.py`)

With `--runtime-dir` and `--strucpp-dir` the server does the whole PLC start-up itself and reports each phase to the HMI: build the ST into a bundle, start the OpenPLC runtime, log in, upload and compile, start the PLC. A failure is surfaced in the HMI header rather than dying silently.

### 8.6 Telemetry layer (P4)

![P4 architecture](img/p4-architecture.png)

An optional, read-only observer ([`server/telemetry/`](../server/telemetry), details in [P4.md](P4.md)). One thread samples the simulation at 10 Hz (a short lock hold) and fans the sample out to four consumers:

- **OPC UA** (asyncua): 49 nodes, 24 of them generated from `plc/tags.yaml`, plus status, production, alarms and analytics. All nodes are read-only for clients; control stays in the PLC.
- **MQTT** (paho, optionally a local amqtt broker): retained state and production, 2 Hz telemetry, QoS 1 events for sorted items, alarms and anomalies, Last Will on the status topic.
- **SQLite historian**: one writer thread, batched inserts, WAL, a bounded queue that drops and counts instead of blocking the plant, retention pruning, down-sampled history and event queries over REST.
- **Anomaly detection**: a robust z-score (median and MAD, learned once from healthy running then frozen, 3 consecutive windows to raise) on belt speed and PLC scan rate, plus a rule for three faults in five minutes. Verdicts go to the alarm board, the historian, MQTT, OPC UA and the HMI.

The reason for the detector is a gap in the PLC's own supervision. The PLC trips on hard limits; a drive that is merely slow keeps it happy. The new `belt_slow` fault shows it: the PLC stays in RUN with no fault, sorting stays correct (tracking is by encoder travel), and OEE performance quietly drops, which only the detector reports.

![History of the P4 verification run](img/p4-history.png)

---

## 9. The web front end

Source: `web/` (Vite, plain JavaScript, Three.js).

- **`scene.js`** (380 lines): the 3D line, with belt, photo-eye, two diverters, three bins, a tower lamp, soft shadows and ACES tone mapping. It is pure presentation: every position comes from the server's snapshot. Between 30 Hz snapshots, item positions are dead-reckoned from belt speed. Sorted items stack visibly in their bins.
- **`hmi.js`**: operator panel, fault-injection card, alarm list with Ack / Acknowledge all, OEE card, event log, and a collapsible live I/O tag table with IEC addresses.
- **`net.js`**: the WebSocket link with reconnect.
- **Honesty in the UI.** When the PLC link is lost the HMI says "PLC link lost" instead of showing a stale RUN, and each state has a one-line hint ("ESTOP is latched in the PLC. Press RESET to clear it").
- **`?fps=N`** caps the render rate for software-GL machines and CI.

---

## 10. Build toolchain

OpenPLC Runtime v4.4.1 does not compile Structured Text itself. It accepts a zip of **STruC++** output, so `tools/build_bundle.py` produces it:

1. `strucpp_compile.mjs` calls the STruC++ library API with `debug: true`, producing the generated C++ **and** `generated_debug.cpp` plus `debug-map.json`.
2. The bundle adds the STruC++ runtime headers, `defines.h` (with the program MD5), an empty `c_blocks.h`, and `conf/modbus_master.json`. Including the master JSON in the zip enables the Modbus master plugin automatically, so the device configuration deploys with the program.
3. `tools/openplc_runtime.py` starts the runtime, logs in (JWT), uploads the zip, waits for compilation and starts the PLC.

Several of these requirements are undocumented or contradicted by the runtime's own docs; they are recorded as findings in [P0.md](P0.md): `generated_debug.cpp` is mandatory (without it the build says SUCCESS but the `.so` fails to load), the master JSON key is `len` not `length` (a wrong key makes the PLC run but never connect), and `/api/ping` needs a JWT.

---

## 11. Verification strategy

Tests are layered from cheap to expensive. Each layer produces something a reader can inspect.

| Layer | What | Where | Result |
|---|---|---|---|
| Unit tests | plant physics (8), tag map and ST consistency (6), server layer (11), alarms and OEE (11), timing guard (2), telemetry (19) | `tests/` | **57 passed** |
| P0 | OpenPLC and Modbus loop on the real runtime: boot, START/STOP, jam timer, latched fault, E-stop priority, restart persistence | `tools/p0_verify.py` | **13 / 13** |
| P1 | 100 items sorted in real time on the real PLC; stop and resume with items on the belt | `tools/p1_verify.py` | **12 / 12** |
| P2 | Real PLC + server + headless Chrome, everything by clicking | `tools/p2_verify.py` | **28 / 28** |
| P3 | Same, plus fault injection, alarms, OEE | `tools/p3_verify.py` | **21 / 21** |
| P4 | Real PLC + real OPC UA and MQTT clients: address space against the PLC image, read-only writes refused, item events and counters against ground truth, slow-belt and repeated-fault detection | `tools/p4_verify.py` | **37 / 37** |
| Probes | minimum-pitch stress (60 items) and an E-stop sweep (22 trials) | `tools/pitch_probe.py`, `tools/estop_probe.py` | see section 12 |

Every verifier writes machine-readable evidence (`docs/*-evidence.json`) containing the pinned runtime and compiler commits, the bundle MD5, and each check with its detail. Nothing in the README is a typed-in claim.

The browser-driven checks wait on the DOM rather than sleeping, so they test what a user would see. Two of their early failures were harness races, not product bugs, and were fixed by waiting for the displayed state.

**Timing, measured on a 2-core non-real-time VM:**

![Timing](img/chart-timing.png)

OpenPLC kept its 20 ms cadence (median 20.1 ms, worst 22.3 ms over 248 writes). A press shows up at the output after one or two scans because each change needs one cycle to be read and one to be written. In the 100-item run the plant loop's worst scheduling lag was 16.6 ms against its 10 ms step. These numbers describe a VM and say nothing about worst-case latency on real hardware.

---

## 12. Findings from testing

### 12.1 The diverter pulse versus item pitch bug

The first P2 run failed one check: an item of type A ended up in bin B. It did not recur on the next run, so it was intermittent.

**Cause.** After a STOP and START with the infeed still on, items bunch up at the plant's minimum pitch of 250 mm. The PLC held each diverter arm out for 300 ms; at 0.5 m/s that is 150 mm of belt travel. The arm reaches ±100 mm, so the *next* item arrived at the edge of the reach window at the instant the arm let go: zero clearance, and whether it was pushed depended on scheduling jitter.

![Clearance](img/pitch-clearance.png)

**Proof on the real PLC.** [`tools/pitch_probe.py`](../tools/pitch_probe.py) turns the worst case into the steady state: 60 items at minimum pitch.

![Confusion matrices](img/pitch-confusion.png)

| Program | Mis-sorted of 60 |
|---|---|
| 300 ms pulses (as first shipped) | **19** (11 type A into bin B, 6 type A into the reject bin, 2 defects into bin B) |
| 150 ms pulses | **0** |

**Fix and guard.** The pulse became `T#150ms`, leaving 75 mm of clearance while still giving the 60 ms arm time to reach the item. [`tests/test_timing.py`](../tests/test_timing.py) parses the pulse times out of the ST file and fails if clearance falls below 50 mm; it fails on the old 300 ms program. The original 100-item result was valid for its 0.45 m pitch; it simply never exercised the minimum pitch. This is why the physics deliberately does not classify items.

### 12.2 E-stop in the middle of a pulse

[`tools/estop_probe.py`](../tools/estop_probe.py) presses E-STOP at a chosen distance of a type-B item from diverter B, recovers (release, RESET, START) and watches where the item ends up. 22 trials on the real PLC (11 offsets, two runs).

![E-stop sweep](img/chart-estop.png)

| Outcome | Trials |
|---|---|
| Item pushed into bin B | 8 |
| Item not pushed, ran on to bin A | 14, and the PLC's `missed_divert` counter rose by one **every time** |
| Silent losses (not pushed and not counted) | **0** |
| Over-reports (pushed, but counter still rose) | 3 |

The honest conclusion is **detection, not rescue**. After an E-stop the belt coasts about 60 mm, and the arm's reach is only ±100 mm, so an item caught in that zone is out of reach by the time the line restarts. What the PLC now guarantees is that it knows and says so. The over-reports occur because the PLC only knows what its limit-switch reading showed before it cut the pulse.

### 12.3 Fault detection latency

![Latency](img/chart-latency.png)

Measured from the click in a headless browser, so they include the click and 50 ms API polling. The PLC timers (orange diamonds) are the floor for the first two. Link loss is stopped by the plant's drive watchdog without any PLC command; when the link returns, the PLC itself notices (heartbeat) and goes to FAULT 3, and the line cannot restart until RESET.

### 12.4 A failure the PLC cannot see

With `belt_slow` injected the PLC stays in RUN with no fault code, because it has no speed measurement to compare against (only an encoder it uses for tracking, which still moves). The statistical detector flagged it 5.3 s after injection (z = -20) and cleared 7.4 s after the repair. Sorting stayed correct for a batch of 8 under the slow belt, because the PLC tracks by encoder travel; the cost showed up as OEE performance (cumulative 0.77 to 0.52). Evidence: [p4-evidence.json](p4-evidence.json). The detectors were validated on simulated data only (section 14).

### 12.5 Smaller findings

- **Boot alarm noise.** `link_lost` and duplicate `estop` alarms appeared at start-up because the runtime auto-runs the cached program while the new one uploads. Fixed by ignoring alarms and resetting the board during the start-up phases.
- **A clock burst.** A closed-loop run once failed because the plant clock was not re-anchored after runtime start-up, so about 8 s of physics were replayed in a burst. The host now re-anchors after any gap over 0.5 s.
- **Position-based E-stop trigger.** A delay-based trigger was too late (the arm had already reached the item); the probe now triggers on item position.

---

## 13. Design decisions and trade-offs

| Decision | Alternative | Why |
|---|---|---|
| OpenPLC as Modbus **master**, plant as slave | Plant writes sensors into `%MW` registers | Real `%IX` / `%IW` inputs; matches remote-I/O practice; no "simulated input" caveat |
| Track items by encoder travel | Track by timers | A stopped belt, a fault or an E-stop cannot desynchronise a distance-based queue |
| Physics does not classify | Plant routes items by their kind | A PLC mistake must show up as a mis-sorted item |
| HMI buttons write plant inputs | HMI sets PLC state | Buttons are field devices; the PLC alone decides |
| NC wiring for STOP and E-STOP | NO contacts | A broken wire fails safe |
| Boot into ESTOP | Boot into IDLE | Fail-safe; an explicit RESET is the operator's acknowledgement |
| Hand-written Modbus slave | `pymodbus` datastore | Deprecation, direct table access, write timestamps |
| One `tags.yaml` | Addresses in three places | Drift is caught by a test |
| Alarms need clear **and** acknowledge | Auto-clearing alarms | Operators must see what happened while they were away |
| Dead link stops the belt on the plant side | Rely on the PLC alone | A drive-level comms timeout works even if the PLC is dead |
| E-stop mid-pulse: detect and report | Try to re-fire the diverter | The item is physically out of reach; claiming a rescue would be dishonest |
| Docker left out of scope | Ship a one-command container | The build environment had no Docker daemon, so it could not be verified; the concept (native runtime plus a documented pinned install) is the same |

---

## 14. Known limits

- **A blind entry sensor is not detected.** If the photo-eye stops seeing items (stuck *off*), nothing downstream disagrees and items run to bin A unsorted. Catching that needs an exit sensor to cross-check counts. A stuck-*on* sensor is caught by the jam timer, but items that pass while it is stuck are not tracked either.
- **Faults were injected on an empty belt**, deliberately, to keep each failure separate.
- **E-stop mid-pulse loses the item**; only detection is implemented.
- **Alarms** are in memory only, with two severities and no shelving or escalation. **OEE** uses a self-defined rated rate and simulation time.
- **Ideal sensors and instant pushes**; no noise, slip or mis-reads.
- **Environment.** Non-real-time VM, software GL, Chrome only, Linux only. Windows and Docker are untested.
- **Security.** The server binds to loopback and checks WebSocket origins, but there is no authentication; it is a local demo, not a deployable HMI. The OPC UA endpoint has no security policy and the embedded MQTT broker is anonymous without TLS, both on loopback.
- **Anomaly detection (P4) is validated on simulated data only.** The thresholds are not tuned to a real machine, the baseline is learned once and frozen (no drift tracking), and the scan-rate detector is covered by synthetic tests only because the real PLC's rate never moved. The historian is a single SQLite file, not a time-series database.

---

## 15. Reproducing it

Linux, Node 22, Python 3.11+. Versions are pinned in [P0.md](P0.md).

```bash
pip install -r requirements.txt -r requirements-dev.txt && python3 -m pytest -q          # 57 unit tests, no PLC needed
git clone https://github.com/Autonomy-Logic/openplc-runtime && git -C openplc-runtime checkout fe0ccceb95406c3ad35ad9aa6490966b8cd09be7
(cd openplc-runtime && sudo ./install.sh --native deps venvs compile)
git clone https://github.com/Autonomy-Logic/STruCpp && git -C STruCpp checkout 5bc4bc3ff6e1fae24abfcec039225a9782b1412a
(cd STruCpp && npm ci && npm run build)
(cd web && npm ci && npm run build)
python3 -m server --runtime-dir ./openplc-runtime --strucpp-dir ./STruCpp                 # then open http://127.0.0.1:8000
#   add --telemetry for OPC UA :4840, an embedded MQTT broker :1883 and the SQLite historian (P4)
```

In the HMI: RESET, START, switch the infeed on. Then try the fault-injection buttons. The verifiers (`tools/p0_verify.py` ... `p4_verify.py`, `pitch_probe.py`, `estop_probe.py`) take the same `--runtime-dir` and `--strucpp-dir` arguments; `python3 tools/record_demo.py ...` re-records the demo GIF and `python3 tools/make_figures.py` regenerates every figure in this report.

---

## 16. What this project demonstrates

| Skill | Where to look |
|---|---|
| IEC 61131-3 Structured Text, timers, edge detection, state machines | [`plc/sorting_line.st`](../plc/sorting_line.st), section 5 |
| Industrial communication (Modbus TCP master/slave, function codes, I/O mapping) | [`bridge/`](../bridge), [`plc/tags.yaml`](../plc/tags.yaml), sections 4 and 7 |
| Fail-safe design (NC wiring, boot in ESTOP, watchdogs, latched faults) | sections 4, 5, 8.1 |
| Fault detection and alarm management | sections 5.3, 8.3, 12.3 |
| Simulation and digital-twin style modelling | [`plant/model.py`](../plant/model.py), section 6 |
| Full-stack engineering (FastAPI, WebSocket, Three.js, Vite) | [`server/`](../server), [`web/`](../web), sections 8 and 9 |
| Test engineering: unit, closed-loop, browser-driven, stress probes, evidence files | section 11 |
| Debugging with data: an intermittent timing bug isolated, measured (19/60 to 0/60), fixed and guarded | section 12.1 |
| Industrial data interfaces: OPC UA information model, MQTT topic design with retained state and Last Will, a time-series historian | section 8.6, [P4.md](P4.md) |
| Simple, explainable anomaly detection that finds a failure the PLC cannot see | sections 8.6 and 12.4 |
| Honest engineering: limits written down, detection not oversold | sections 12.2 and 14 |

**Roadmap:** an exit sensor to catch a blind entry sensor, drift-tracking baselines, and security for the OPC UA and MQTT endpoints.
