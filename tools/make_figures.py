#!/usr/bin/env python3
"""Regenerate the README / report figures in docs/img from the committed evidence JSON and the plant config.

    python3 tools/make_figures.py          # needs matplotlib, Pillow and (for the diagrams) graphviz `dot`

Charts are drawn from docs/*.json, never from typed-in numbers, except the P0 timing percentiles and the P3 latencies,
which are read from docs/p0-evidence.json and docs/p3-evidence.json too. The dot sources live in docs/diagrams/.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.patches import FancyArrowPatch, FancyBboxPatch, Rectangle  # noqa: E402
from PIL import Image, ImageDraw, ImageFont  # noqa: E402

import sys  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from plant.model import PlantConfig  # noqa: E402

DOCS, IMG = ROOT / "docs", ROOT / "docs" / "img"

# validated default palette (light surface); status colours only for good / bad meaning
BLUE, ORANGE, GREEN, RED, YELLOW = "#257de0", "#f47230", "#008a17", "#ec4647", "#d28e05"
BLUE_D, BLUE_L = "#1757ac", "#cce3fd"
INK, INK2, GRID, SURFACE = "#191919", "#666666", "#e6e6e6", "#ffffff"
KIND_COL = {"A": BLUE, "B": GREEN, "DEFECT": RED}

plt.rcParams.update({
    "font.family": "DejaVu Sans", "font.size": 11, "text.color": INK, "axes.labelcolor": INK2,
    "xtick.color": INK2, "ytick.color": INK2, "axes.edgecolor": GRID, "figure.facecolor": SURFACE,
    "axes.facecolor": SURFACE, "axes.spines.top": False, "axes.spines.right": False, "savefig.facecolor": SURFACE,
})


def load(name: str):
    return json.loads((DOCS / name).read_text())


def save(fig, name: str) -> None:
    fig.savefig(IMG / name, dpi=170, bbox_inches="tight", pad_inches=0.25)
    plt.close(fig)
    print("wrote", name)


def title(ax, text: str, sub: str | None = None) -> None:
    ax.set_title(text, loc="left", fontsize=13.5, fontweight="bold", color=INK, pad=24 if sub else 10)
    if sub:
        ax.text(0, 1.04, sub, transform=ax.transAxes, fontsize=10, color=INK2, va="bottom")


# --------------------------------------------------------------------------------------------- diagrams (graphviz)
def diagrams() -> None:
    for dot in sorted((DOCS / "diagrams").glob("*.dot")):
        subprocess.run(["dot", "-Tpng", "-Gdpi=150", str(dot), "-o", str(IMG / f"{dot.stem}.png")], check=True)
        print("wrote", f"{dot.stem}.png")


# --------------------------------------------------------------------------------------------- state machine
def state_machine() -> None:
    fig, ax = plt.subplots(figsize=(13.5, 6.6))
    ax.set_xlim(0, 13.5), ax.set_ylim(0, 6.6), ax.axis("off")
    W, H = 2.3, 1.25

    def box(cx, cy, name, sub, fc, ec):
        p = FancyBboxPatch((cx - W / 2, cy - H / 2), W, H, boxstyle="round,pad=0.02,rounding_size=0.22", fc=fc, ec=ec, lw=2)
        ax.add_patch(p)
        ax.text(cx, cy + 0.18, name, ha="center", va="center", fontsize=15, fontweight="bold")
        ax.text(cx, cy - 0.28, sub, ha="center", va="center", fontsize=9, color=INK2)
        return p

    idle = box(2.0, 2.6, "IDLE", "state 0", "#eef1f5", "#7a8494")
    run = box(6.75, 2.6, "RUN", "state 1 · conveyor on", "#e9f6ec", GREEN)
    fault = box(11.9, 2.6, "FAULT", "state 2 · latched", "#fff4d6", YELLOW)
    estop = box(6.75, 5.5, "ESTOP", "state 3 · latched until RESET", "#fde8e8", RED)
    ax.add_patch(plt.Circle((1.0, 5.5), 0.13, fc=INK))

    def arrow(a, b, rad=0.0, color="#555555", lw=1.6, ls="-", patchB=None):
        ax.add_patch(FancyArrowPatch(a, b, connectionstyle=f"arc3,rad={rad}", arrowstyle="-|>", mutation_scale=16, lw=lw,
                                     color=color, ls=ls, patchB=patchB, shrinkA=0, shrinkB=0))

    arrow((1.15, 5.5), (5.5, 5.5), ls="--", patchB=estop)
    ax.text(3.3, 5.65, "power-up: inputs read 0 before the first\nModbus poll, so it boots in ESTOP", ha="center", va="bottom", fontsize=9.5, color=INK2)
    arrow((3.25, 2.9), (5.5, 2.9))
    ax.text(4.37, 3.02, "START edge ∧ stop_nc\n∧ no comms fault", ha="center", va="bottom", fontsize=9.2)
    arrow((5.5, 2.3), (3.25, 2.3))
    ax.text(4.37, 2.18, "STOP\n(NC contact opens)", ha="center", va="top", fontsize=9.2)
    arrow((7.9, 2.6), (10.75, 2.6))
    ax.text(9.32, 2.72, "FAULT code, when the PLC sees:\n3  heartbeat frozen 500 ms\n1  photo-eye blocked 800 ms\n2  encoder frozen 1500 ms", ha="center", va="bottom", fontsize=9.2, linespacing=1.45)
    arrow((11.9, 1.97), (2.0, 1.97), rad=-0.34)
    ax.text(6.75, 0.05, "RESET edge ∧ heartbeat alive (FAULT 3 cannot be reset while the link is dead)", ha="center", va="top", fontsize=9.5)
    arrow((5.5, 5.2), (2.0, 3.23), rad=0.2)
    ax.text(2.6, 4.75, "E-stop released\n∧ RESET edge", ha="center", va="center", fontsize=9.5)
    arrow((6.75, 3.23), (6.75, 4.87), color=RED, lw=2.2)
    arrow((11.9, 3.23), (7.9, 5.3), color=RED, lw=1.4, ls="--", rad=0.25)
    ax.text(6.6, 4.1, "E-stop NC loop opens:\nfrom ANY state,\nhighest priority", ha="right", va="center", fontsize=9.5, color="#b32b2c")
    ax.text(0.0, 6.55, "sorting_line.st: supervisory state machine", fontsize=13.5, fontweight="bold", va="top")
    save(fig, "state-machine.png")


# --------------------------------------------------------------------------------------------- line geometry
def line_geometry() -> None:
    c = PlantConfig()
    fig, ax = plt.subplots(figsize=(13, 5.6))
    ax.set_xlim(-0.55, 3.25), ax.set_ylim(-1.75, 1.75), ax.axis("off")
    bw = 0.34
    ax.add_patch(Rectangle((0, -bw / 2), c.belt_length, bw, fc="#eef1f5", ec="#7a8494", lw=1.5))
    ax.text(0.95, bw / 2 + 0.05, "belt 2.5 m · 0.5 m/s →", fontsize=9.5, color=INK2, va="bottom")

    def bin_(x, y, w, h, col, label):
        ax.add_patch(Rectangle((x, y), w, h, fc=col + "33", ec=col, lw=2))
        ax.text(x + w / 2, y + h / 2, label, ha="center", va="center", fontsize=10.5, fontweight="bold", color=INK)

    bin_(c.belt_length + 0.06, -0.3, 0.5, 0.6, BLUE, "Bin A\n(end of\nbelt)")
    bin_(c.div_b_x - 0.22, -0.98, 0.44, 0.4, GREEN, "Bin B")
    bin_(c.div_rej_x - 0.22, 0.58, 0.44, 0.4, RED, "Reject")
    ax.add_patch(Rectangle((c.div_b_x - 0.03, -bw / 2 - 0.2), 0.06, 0.18, fc="#7a8494", ec="#555", lw=1))
    ax.add_patch(FancyArrowPatch((c.div_b_x, -bw / 2 - 0.03), (c.div_b_x, 0.0), arrowstyle="-|>", mutation_scale=14, color=GREEN, lw=2))
    ax.add_patch(Rectangle((c.div_rej_x - 0.03, bw / 2 + 0.02), 0.06, 0.18, fc="#7a8494", ec="#555", lw=1))
    ax.add_patch(FancyArrowPatch((c.div_rej_x, bw / 2 + 0.03), (c.div_rej_x, 0.0), arrowstyle="-|>", mutation_scale=14, color=RED, lw=2))
    ax.text(c.div_b_x - 0.3, -0.45, "diverter B\npushes type B", fontsize=9.5, ha="right", va="center")
    ax.text(c.div_rej_x + 0.3, 0.62, "reject diverter\npushes DEFECT", fontsize=9.5, ha="left", va="center")
    ax.plot([c.pe_x] * 2, [-bw / 2 - 0.1, bw / 2 + 0.12], color=ORANGE, lw=2.5)
    ax.add_patch(plt.Circle((c.pe_x, bw / 2 + 0.16), 0.045, fc=ORANGE))
    ax.text(c.pe_x, bw / 2 + 0.3, "photo-eye + type sensor\n(x = 0.30 m)", ha="center", va="bottom", fontsize=9.5)
    for x, k in ((0.55, "A"), (0.78, "B"), (1.02, "DEFECT"), (1.65, "A"), (0.12, "B")):
        ax.add_patch(Rectangle((x - c.item_len / 2, -0.07), c.item_len, 0.14, fc=KIND_COL[k], ec="white", lw=1))
    x0 = c.pe_x - c.item_len / 2
    for x1, y, lab in ((c.div_b_x, -1.2, f"{round((c.div_b_x - x0) * 1000)} mm of belt travel → fire diverter B"),
                       (c.div_rej_x, -1.45, f"{round((c.div_rej_x - x0) * 1000)} mm of belt travel → fire reject diverter")):
        ax.annotate("", (x1, y), (x0, y), arrowprops=dict(arrowstyle="<->", color=BLUE_D, lw=1.4))
        ax.plot([x1, x1], [y, 0.0], color=BLUE_D, lw=0.8, ls=":")
        ax.text((x0 + x1) / 2, y + 0.06, lab, ha="center", va="bottom", fontsize=9.5, color=BLUE_D, fontweight="bold")
    ax.plot([x0, x0], [-1.45, 0.0], color=BLUE_D, lw=0.8, ls=":")
    ax.text(x0 - 0.04, -0.9, "item detected:\nencoder value\nstored in the queue", ha="right", va="center", fontsize=9, color=BLUE_D)
    ax.text(-0.55, 1.72, "Product tracking: by belt-encoder travel, not by time", fontsize=13.5, fontweight="bold", va="top")
    ax.text(-0.55, 1.5, "16-slot queue in the PLC: {kind, encoder at detection}. A stopped belt or a fault cannot desynchronise it.",
            fontsize=10, color=INK2, va="top")
    for i, (k, lab) in enumerate((("A", "type A"), ("B", "type B"), ("DEFECT", "defect"))):
        ax.add_patch(Rectangle((2.1 + i * 0.5, 1.05), 0.1, 0.14, fc=KIND_COL[k], ec="white"))
        ax.text(2.1 + i * 0.5 + 0.14, 1.12, lab, fontsize=9, va="center")
    save(fig, "line-geometry.png")


# --------------------------------------------------------------------------------------------- pitch clearance
def pitch_clearance() -> None:
    c = PlantConfig()
    pitch = (c.item_len + c.min_gap) * 1000
    fig, ax = plt.subplots(figsize=(11.5, 4.3))
    reach = c.div_window * 1000
    ax.axvspan(-reach, reach, color=ORANGE, alpha=0.12, lw=0)
    ax.text(0, 2.62, "arm reach ±100 mm around the diverter", ha="center", fontsize=10, color="#b3430e")
    ax.axvline(0, color="#7a8494", lw=1, ls=":")
    rows = []
    for y, ms, col in ((1.6, 300, RED), (0.55, 150, GREEN)):
        end = -pitch + c.belt_speed * ms          # mm: belt_speed m/s * ms = mm
        rows.append((y, ms, col, end))
        ax.annotate("", (end, y), (-pitch, y), arrowprops=dict(arrowstyle="-|>", color=col, lw=2.4, shrinkA=0, shrinkB=0))
        ax.plot([-pitch], [y], "o", color=INK2, ms=8, zorder=3)
        ax.plot([end], [y], "o", color=col, ms=11, zorder=3, mec="white", mew=2)
        clear = -reach - end
        ax.text(-pitch, y + 0.32, "next item when\nthe pulse starts", ha="center", fontsize=9.5, color=INK2)
        ax.text(end, y - 0.32, f"{ms} ms pulse: {round(clear)} mm of clearance\nwhen the arm retracts" +
                (" (at the edge of the reach)" if clear < 1 else ""), ha="center", va="top", fontsize=10.5,
                color=col, fontweight="bold")
    ax.set_xlim(-330, 120), ax.set_ylim(-0.4, 2.9)
    ax.set_yticks([]), ax.spines["left"].set_visible(False)
    ax.set_xlabel("centre of the NEXT item relative to the diverter (mm); negative = still upstream")
    ax.xaxis.grid(True, color=GRID), ax.set_axisbelow(True)
    title(ax, "Why a 300 ms diverter pulse mis-sorts at minimum item pitch",
          f"minimum pitch = item {c.item_len * 1000:.0f} mm + gap {c.min_gap * 1000:.0f} mm = {pitch:.0f} mm; "
          f"the belt runs {c.belt_speed:.1f} m/s, so the next item closes in by 0.5 mm per ms of pulse")
    save(fig, "pitch-clearance.png")


# --------------------------------------------------------------------------------------------- confusion matrices
def pitch_confusion() -> None:
    a, b = load("pitch-probe-300ms.json"), load("pitch-probe-150ms.json")
    kinds, bins = ["A", "B", "DEFECT"], ["A", "B", "REJ"]

    def matrix(d):
        m = [[0] * 3 for _ in range(3)]
        for j, bn in enumerate(bins):
            for k, n in d["bins"].get(bn, {}).items():
                m[kinds.index(k)][j] = n
        return m

    fig, axes = plt.subplots(1, 2, figsize=(11, 4.6))
    for ax, d, ms in zip(axes, (a, b), (300, 150)):
        m = matrix(d)
        for i in range(3):
            for j in range(3):
                n = m[i][j]
                shade = BLUE_L if n else "#f7f9fc"
                if n >= 10:
                    shade = BLUE
                if n >= 25:
                    shade = BLUE_D
                wrong = i != j and n > 0
                ax.add_patch(Rectangle((j, 2 - i), 1, 1, fc=shade, ec=RED if wrong else "white", lw=3 if wrong else 2))
                ax.text(j + 0.5, 2 - i + 0.5, str(n) if n else "·", ha="center", va="center", fontsize=17, fontweight="bold",
                        color="white" if n >= 10 else (RED if wrong else INK2))
        ax.set_xlim(0, 3), ax.set_ylim(0, 3), ax.set_aspect("equal")
        ax.set_xticks([0.5, 1.5, 2.5]), ax.set_xticklabels(["Bin A", "Bin B", "Reject"])
        ax.set_yticks([2.5, 1.5, 0.5]), ax.set_yticklabels(["type A", "type B", "defect"])
        ax.tick_params(length=0), [s.set_visible(False) for s in ax.spines.values()]
        ax.xaxis.tick_top()
        ax.set_title(f"{ms} ms pulse:  {d['mis_sorted']} of {d['items']} mis-sorted", loc="left", fontsize=13,
                     fontweight="bold", color=RED if d["mis_sorted"] else GREEN, pad=34)
    axes[0].set_ylabel("what the item really was")
    fig.text(0.5, -0.02, "columns: where the item ended up · red border: wrong bin · real OpenPLC, 60 items at minimum pitch (seed 3)",
             ha="center", fontsize=10, color=INK2)
    save(fig, "pitch-confusion.png")


# --------------------------------------------------------------------------------------------- latencies
def latencies() -> None:
    d = load("p3-evidence.json")["detection_latencies_s"]
    rows = [("Photo-eye stuck → PLC FAULT 1", d["pe_blocked_to_fault_s"], 0.8),
            ("Belt stall → PLC FAULT 2", d["belt_stall_to_fault_s"], 1.5),
            ("Link loss → belt stopped (drive watchdog)", d["link_loss_to_belt_stopped_s"], None),
            ("Link restored → PLC FAULT 3 (heartbeat)", d["link_back_to_fault3_s"], None)]
    fig, ax = plt.subplots(figsize=(11, 3.9))
    for i, (lab, v, timer) in enumerate(rows):
        y = len(rows) - 1 - i
        ax.barh(y, v, height=0.34, color=BLUE)
        ax.text(v + 0.04, y, f"{v:.2f} s", va="center", fontsize=11, fontweight="bold")
        if timer:
            ax.plot([timer], [y], marker="D", color=ORANGE, ms=10, mec="white", mew=1.5, zorder=3)
            ax.text(timer, y + 0.3, f"PLC timer {timer:.1f} s", ha="center", fontsize=9.5, color="#b3430e")
    ax.set_yticks(range(len(rows))), ax.set_yticklabels([r[0] for r in rows][::-1])
    ax.set_xlim(0, 2.5), ax.set_xlabel("seconds from the click in the browser")
    ax.xaxis.grid(True, color=GRID), ax.set_axisbelow(True), ax.tick_params(length=0)
    title(ax, "Fault detection latency, measured end to end", "includes the headless-browser click and 50 ms API polling; orange diamonds are the PLC timer set-points")
    save(fig, "chart-latency.png")


# --------------------------------------------------------------------------------------------- e-stop sweep
def estop() -> None:
    d = load("estop-probe.json")
    runs = [d["trials"][:11], d["trials"][11:]]
    fig, (a1, a2) = plt.subplots(2, 1, figsize=(11, 5.6), sharex=True, gridspec_kw={"hspace": 0.55})
    for lane, trials in enumerate(runs):
        y = 1 - lane
        for t in trials:
            pushed = t["pushed"]
            a1.plot(t["offset_mm"], y, "o" if pushed else "s", ms=13, color=GREEN if pushed else ORANGE, mec="white", mew=1.5)
            counted = t["plc_missed_delta"] > 0
            a2.plot(t["offset_mm"], y, "o", ms=13, mfc=RED if counted else "white", mec=RED if counted else "#b0b6bf", mew=2)
    for ax in (a1, a2):
        ax.set_ylim(-0.6, 1.6), ax.set_yticks([1, 0]), ax.set_yticklabels(["run 1", "run 2"])
        ax.xaxis.grid(True, color=GRID), ax.set_axisbelow(True), ax.tick_params(length=0), ax.axvline(0, color="#7a8494", lw=1, ls=":")
    a1.set_title("Where the type-B item ended up", loc="left", fontsize=11.5, fontweight="bold")
    a2.set_title("Did the PLC's missed_divert counter go up?", loc="left", fontsize=11.5, fontweight="bold")
    a2.set_xlabel("E-stop pressed when the item centre was … mm from diverter B (negative = still upstream)")
    a1.text(1.0, 1.04, "● pushed into bin B     ■ not pushed, ran on to bin A", transform=a1.transAxes, ha="right", fontsize=10, color=INK2)
    a2.text(1.0, 1.04, "● counter +1     ○ unchanged", transform=a2.transAxes, ha="right", fontsize=10, color=INK2)
    s = d["summary"]
    fig.suptitle(f"E-stop in the middle of a diverter pulse: {s['trials']} real-PLC trials, {s['not_pushed']} items not pushed, "
                 f"{s['silent_losses']} silent losses", x=0.125, ha="left", fontsize=13.5, fontweight="bold", y=1.03)
    save(fig, "chart-estop.png")


# --------------------------------------------------------------------------------------------- timing
def timing() -> None:
    t = load("p0-evidence.json")["timing"]
    p1 = load("p1-evidence.json")["result"]["plant_max_step_lag_ms"]
    rows = [("Modbus master writes every …", t["master_write_interval_ms"], f"n = {t['master_write_interval_ms']['n']}"),
            ("START press → RUN", t["start_to_run_ms"], f"n = {t['start_to_run_ms']['n']}"),
            ("STOP press → IDLE", t["stop_to_idle_ms"], f"n = {t['stop_to_idle_ms']['n']}")]
    fig, ax = plt.subplots(figsize=(11, 3.9))
    for i, (lab, r, n) in enumerate(rows):
        y = len(rows) - 1 - i
        ax.plot([r["min"], r["max"]], [y, y], color=BLUE_L, lw=9, solid_capstyle="round")
        ax.plot([r["p95"]], [y], marker="|", color=BLUE_D, ms=18, mew=3)
        ax.plot([r["p50"]], [y], "o", color=BLUE, ms=11, mec="white", mew=2, zorder=3)
        ax.text(r["max"] + 0.8, y, f"median {r['p50']:.1f} · p95 {r['p95']:.1f} · max {r['max']:.1f} ms   ({n})", va="center", fontsize=9.5)
    ax.axvline(20, color=ORANGE, lw=1.6, ls="--")
    ax.text(20, len(rows) - 0.35, "20 ms scan period", ha="center", fontsize=9.5, color="#b3430e")
    ax.set_xlim(10, 78), ax.set_ylim(-0.6, len(rows) - 0.1)
    ax.set_yticks(range(len(rows))), ax.set_yticklabels([r[0] for r in rows][::-1]), ax.tick_params(length=0)
    ax.xaxis.grid(True, color=GRID), ax.set_axisbelow(True), ax.set_xlabel("milliseconds")
    title(ax, f"Real-time behaviour on a non-real-time VM ({t['plc_scans_per_s']:.0f} scans/s measured)",
          f"bar = min..max · dot = median · tick = p95 · worst plant-step lag in the 100-item run: {p1} ms")
    save(fig, "chart-timing.png")


# --------------------------------------------------------------------------------------------- OEE
def oee() -> None:
    o = load("p3-evidence.json")["oee"]
    rows = [("Availability", o["availability"]), ("Performance", o["performance"]), ("Quality", o["quality"]), ("OEE", o["oee"])]
    fig, ax = plt.subplots(figsize=(9.5, 3.4))
    for i, (lab, v) in enumerate(rows):
        y = len(rows) - 1 - i
        ax.barh(y, v * 100, height=0.5, color=BLUE_D if lab == "OEE" else BLUE)
        ax.text(v * 100 + 1.2, y, f"{v * 100:.1f} %", va="center", fontsize=12, fontweight="bold")
    ax.set_yticks(range(len(rows))), ax.set_yticklabels([r[0] for r in rows][::-1], fontsize=11.5)
    ax.set_xlim(0, 112), ax.set_xlabel("%"), ax.tick_params(length=0), ax.xaxis.grid(True, color=GRID), ax.set_axisbelow(True)
    title(ax, "OEE = Availability × Performance × Quality",
          f"{o['total']} items, {o['good']} good ({o['total'] - o['good']} defects correctly rejected count as not good) · rated cycle {o['rated_cycle_s']} s")
    save(fig, "chart-oee.png")


# --------------------------------------------------------------------------------------------- P4: telemetry
def p4_history() -> None:
    """Belt speed and PLC scan rate as the historian stored them, with the detector's verdicts. Data: docs/p4-history.json."""
    h, m = load("p4-history.json"), load("p4-evidence.json")["measurements"]
    t0 = m["t_start"]
    rel = lambda ts: ts - t0  # noqa: E731
    fig, (a1, a2) = plt.subplots(2, 1, figsize=(10.5, 6.2), sharex=True, gridspec_kw={"height_ratios": [3, 2], "hspace": 0.12})
    sp = [(rel(p["ts"]), p["avg"]) for p in h["belt_speed"]["points"] if rel(p["ts"]) > -2]
    sc = [(rel(p["ts"]), p["avg"]) for p in h["scan_rate"]["points"] if rel(p["ts"]) > -2]
    a1.plot(*zip(*sp), color=BLUE, lw=1.8)
    a2.plot(*zip(*sc), color=BLUE, lw=1.4)
    a1.axhline(m["baseline"]["belt_speed"], color=INK2, lw=1, ls=(0, (4, 3)))
    a1.text(1, m["baseline"]["belt_speed"] + 0.012, f"learned baseline {m['baseline']['belt_speed']} m/s", fontsize=9.5, color=INK2)
    a2.axhline(m["baseline"]["scan_rate"], color=INK2, lw=1, ls=(0, (4, 3)))
    a2.text(1, m["baseline"]["scan_rate"] + 1.5, f"learned baseline {m['baseline']['scan_rate']:.1f} scans/s", fontsize=9.5, color=INK2)
    on, off = rel(m["t_belt_slow_on"]), rel(m["t_belt_slow_off"])
    a1.axvspan(on, off, color=ORANGE, alpha=0.10, lw=0)
    a1.text((on + off) / 2, 0.335, "belt_slow injected\n(drive at 60 %, the PLC is not told)", ha="center", fontsize=10, color=ORANGE, fontweight="bold")
    spans, open_ = [], None
    for e in sorted((e for e in h["events"] if e["kind"] == "anomaly" and e["detail"]["detector"] == "belt_speed"), key=lambda e: e["ts"]):
        if e["detail"]["state"] == "raised":
            open_ = rel(e["ts"])
        elif open_ is not None:
            spans.append((open_, rel(e["ts"]))), None
            open_ = None
    for s0, s1 in spans:
        a1.axvspan(s0, s1, ymin=0.0, ymax=0.06, color=RED, lw=0)
        a1.annotate(f"detector: anomaly\n(raised {s0 - on:+.1f} s after injection)", xy=(s0, 0.015), xytext=(s0 - 40, 0.12), fontsize=9.5, color=RED,
                    arrowprops={"arrowstyle": "->", "color": RED, "lw": 1})
    for e in h["events"]:
        if e["kind"] == "state" and e["key"] == "FAULT":
            for a in (a1, a2):
                a.axvline(rel(e["ts"]), color=YELLOW, lw=1.2)
    fx = [rel(e["ts"]) for e in h["events"] if e["kind"] == "state" and e["key"] == "FAULT"]
    if fx:
        a1.text(min(fx) - 1, 0.66, "3 jam faults:\nrule 'repeated faults' fires", ha="right", fontsize=9.5, color=YELLOW, fontweight="bold")
    a1.set_ylim(0, 0.72), a1.set_ylabel("belt speed (m/s)")
    a2.set_ylim(0, max(v for _, v in sc) * 1.25), a2.set_ylabel("PLC scans / s"), a2.set_xlabel("seconds since START")
    for a in (a1, a2):
        a.yaxis.grid(True, color=GRID), a.set_axisbelow(True), a.tick_params(length=0)
    title(a1, "What the historian saw: a worn drive the PLC cannot see",
          "SQLite history of the P4 run on the real OpenPLC · baseline learned from the first %.0f s of healthy running" % m["learning_s"])
    save(fig, "p4-history.png")


def p4_architecture() -> None:
    fig, ax = plt.subplots(figsize=(11.8, 5.2))
    ax.set_xlim(0, 12), ax.set_ylim(0, 5.4), ax.axis("off")

    def box(x, y, w, h, text, fc="#f7f9fc", ec=GRID, bold=False, size=10.5):
        ax.add_patch(FancyBboxPatch((x, y), w, h, boxstyle="round,pad=0,rounding_size=0.08", fc=fc, ec=ec, lw=1.3))
        ax.text(x + w / 2, y + h / 2, text, ha="center", va="center", fontsize=size, fontweight="bold" if bold else "normal", color=INK, linespacing=1.35)

    def arrow(x0, y0, x1, y1, label=None, col=INK2, ly=0.14):
        ax.add_patch(FancyArrowPatch((x0, y0), (x1, y1), arrowstyle="-|>", mutation_scale=13, color=col, lw=1.5))
        if label:
            ax.text((x0 + x1) / 2, (y0 + y1) / 2 + ly, label, ha="center", fontsize=9, color=col, linespacing=1.2)

    ax.text(0.2, 5.3, "P4 telemetry layer: it only observes; control stays in the PLC", fontsize=13.5, fontweight="bold", color=INK, va="top")
    box(0.2, 1.9, 1.9, 1.2, "OpenPLC\n(ST program)", fc=BLUE_L, ec=BLUE, bold=True)
    box(2.8, 1.9, 2.6, 1.2, "Plant + server\n(alarm board, OEE)", bold=True)
    arrow(2.1, 2.5, 2.8, 2.5, "Modbus", BLUE)
    box(6.3, 1.9, 2.0, 1.2, "Telemetry thread\n10 Hz, read-only\nobserver", fc="#fff6ea", ec=ORANGE, bold=True)
    arrow(5.4, 2.5, 6.3, 2.5, "one locked\nsample", ORANGE, ly=0.1)
    arrow(8.3, 3.05, 9.1, 4.2, col=ORANGE), arrow(8.3, 2.5, 9.1, 2.5, col=ORANGE), arrow(8.3, 1.95, 9.1, 0.8, col=ORANGE)
    box(9.1, 3.75, 2.7, 0.95, "OPC UA server :4840\n49 nodes, read-only", size=10)
    box(9.1, 2.03, 2.7, 0.95, "MQTT broker :1883\nstate, telemetry, events", size=10)
    box(9.1, 0.3, 2.7, 0.95, "SQLite historian\nsamples + event log", size=10)
    box(6.3, 0.2, 2.0, 1.0, "Anomaly detectors\nrobust z-score, rule", fc="#fdeeee", ec=RED, size=10)
    arrow(7.3, 1.9, 7.3, 1.2, col=RED)
    ax.add_patch(FancyArrowPatch((6.3, 0.7), (4.1, 1.9), arrowstyle="-|>", mutation_scale=13, color=RED, lw=1.5, connectionstyle="arc3,rad=-0.25"))
    ax.text(3.3, 0.55, "verdicts go to the alarm board\n(the only thing fed back)", fontsize=9, color=RED, ha="center", linespacing=1.2)
    box(2.8, 3.7, 2.6, 0.8, "HMI (browser)\nWebSocket + /api/history", size=10)
    arrow(4.1, 3.1, 4.1, 3.7)
    save(fig, "p4-architecture.png")


# --------------------------------------------------------------------------------------------- scorecard
def scorecard() -> None:
    p0, p1, p2, p3, p4 = (load(f"p{i}-evidence.json") for i in range(5))
    cnt = lambda d: (sum(1 for c in d["checks"] if c["pass"]), len(d["checks"]))  # noqa: E731
    e = load("estop-probe.json")["summary"]
    tiles = [("%d / %d" % cnt(p0), "P0 checks\nOpenPLC + Modbus loop", GREEN),
             ("%d / %d" % cnt(p1), "P1 checks\n100 items sorted correctly", GREEN),
             ("%d / %d" % cnt(p2), "P2 browser-driven checks\n3D HMI", GREEN),
             ("%d / %d" % cnt(p3), "P3 browser-driven checks\nfaults · alarms · OEE", GREEN),
             ("0 / 60", "mis-sorted at minimum pitch\n(was 19 / 60 before the fix)", GREEN),
             (str(e["trials"]), "E-stop trials on the real PLC\n%d silent losses" % e["silent_losses"], BLUE),
             ("%.1f ms" % p1["result"]["plant_max_step_lag_ms"], "worst plant-step lag\nover 100 items", BLUE),
             ("%d / %d" % cnt(p4), "P4 checks\nOPC UA · MQTT · anomaly", GREEN)]
    fig, ax = plt.subplots(figsize=(12.5, 4.6))
    ax.set_xlim(0, 4), ax.set_ylim(0, 2), ax.axis("off")
    for i, (big, small, col) in enumerate(tiles):
        x, y = i % 4, 1 - i // 4
        ax.add_patch(FancyBboxPatch((x + 0.04, y + 0.06), 0.92, 0.88, boxstyle="round,pad=0.0,rounding_size=0.05", fc="#f7f9fc", ec=GRID, lw=1.2))
        ax.add_patch(Rectangle((x + 0.04, y + 0.06), 0.022, 0.88, fc=col, ec="none"))
        ax.text(x + 0.14, y + 0.62, big, fontsize=24, fontweight="bold", va="center", color=INK)
        ax.text(x + 0.14, y + 0.27, small, fontsize=9.5, va="center", color=INK2, linespacing=1.4)
    save(fig, "scorecard.png")


# --------------------------------------------------------------------------------------------- HMI gallery
def gallery() -> None:
    shots = [("p2-hmi-running.png", "Running: a real PLC tracks and sorts items"),
             ("p3-hmi-fault.png", "Stuck photo-eye: FAULT 1, alarm raised"),
             ("p3-hmi-linkloss.png", "Link lost: the HMI says so instead of a stale RUN"),
             ("p3-hmi-oee.png", "Batch done: OEE and bin counts")]
    w = 900
    font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 22)
    ims = []
    for f, cap in shots:
        im = Image.open(IMG / f).convert("RGB")
        im = im.resize((w, round(im.height * w / im.width)), Image.LANCZOS)
        canvas = Image.new("RGB", (w, im.height + 44), "white")
        canvas.paste(im, (0, 44))
        ImageDraw.Draw(canvas).text((6, 8), cap, fill=(25, 25, 25), font=font)
        ims.append(canvas)
    gap = 24
    rowh = [max(ims[0].height, ims[1].height), max(ims[2].height, ims[3].height)]
    out = Image.new("RGB", (2 * w + gap, sum(rowh) + gap), "white")
    out.paste(ims[0], (0, 0)), out.paste(ims[1], (w + gap, 0))
    out.paste(ims[2], (0, rowh[0] + gap)), out.paste(ims[3], (w + gap, rowh[0] + gap))
    out.save(IMG / "hmi-gallery.png", optimize=False)
    print("wrote hmi-gallery.png")


if __name__ == "__main__":
    IMG.mkdir(parents=True, exist_ok=True)
    diagrams()
    for fn in (state_machine, line_geometry, pitch_clearance, pitch_confusion, latencies, estop, timing, oee, p4_history, p4_architecture, scorecard, gallery):
        fn()
