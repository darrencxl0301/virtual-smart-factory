"""SQLite historian: periodic samples plus an event log, written by one background thread.

The plant loop never touches the database. ``add_sample`` / ``add_event`` only put rows on a queue; a writer thread
flushes them in batches (WAL mode, one transaction per batch). Reads open their own read-only connection, so the
HMI can query while the writer is busy. Old samples are pruned (default 24 h of 10 Hz data is under 1 M rows).
"""
from __future__ import annotations

import json
import queue
import sqlite3
import threading
import time
from pathlib import Path

SAMPLE_COLS = ("ts", "t", "state", "fault", "belt_speed", "encoder", "scan_rate", "lag_ms", "on_belt", "total_in", "missed", "link_ok")
SIGNALS = ("belt_speed", "scan_rate", "lag_ms", "on_belt", "state", "fault", "encoder", "total_in", "missed")   # queryable columns
STATE_CODE = {"IDLE": 0, "RUN": 1, "FAULT": 2, "ESTOP": 3}

SCHEMA = """
CREATE TABLE IF NOT EXISTS samples(ts REAL NOT NULL, t REAL, state INTEGER, fault INTEGER, belt_speed REAL, encoder INTEGER,
    scan_rate REAL, lag_ms REAL, on_belt INTEGER, total_in INTEGER, missed INTEGER, link_ok INTEGER);
CREATE INDEX IF NOT EXISTS samples_ts ON samples(ts);
CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, ts REAL NOT NULL, kind TEXT NOT NULL, key TEXT, detail TEXT);
CREATE INDEX IF NOT EXISTS events_ts ON events(ts);
CREATE INDEX IF NOT EXISTS events_kind ON events(kind, ts);
"""


class Historian:
    def __init__(self, path: str | Path, retention_h: float = 24.0, event_retention_days: float = 30.0, flush_s: float = 1.0) -> None:
        self.path = str(path)
        self.retention_s, self.event_retention_s, self.flush_s = retention_h * 3600, event_retention_days * 86400, flush_s
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._q: queue.Queue = queue.Queue(maxsize=50000)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.dropped = 0
        self.written = 0
        self.rows = 0
        self.last_error: str | None = None
        con = sqlite3.connect(self.path)
        con.executescript(SCHEMA)
        con.execute("PRAGMA journal_mode=WAL")
        con.commit()
        con.close()

    # ---- writing ---------------------------------------------------------------------------------
    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="historian", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(5)

    def add_sample(self, s: dict) -> None:
        row = (s["ts"], s["t"], STATE_CODE.get(s["state"], -1), s["fault_code"], s["belt_speed"], s["encoder"], s["scan_rate"],
               s["lag_ms"], s["on_belt"], s["total_in"], s["missed"], int(bool(s["link_ok"])))
        self._put(("s", row))

    def add_event(self, ts: float, kind: str, key: str | None, detail: dict) -> None:
        self._put(("e", (ts, kind, key, json.dumps(detail, separators=(",", ":")))))

    def _put(self, item) -> None:
        try:
            self._q.put_nowait(item)
        except queue.Full:
            self.dropped += 1

    def flush(self, timeout: float = 5.0) -> None:
        """Block until everything queued so far is on disk (tests, shutdown)."""
        end = time.time() + timeout
        while not self._q.empty() and time.time() < end:
            time.sleep(0.02)
        time.sleep(self.flush_s * 1.2)

    def _run(self) -> None:
        con = sqlite3.connect(self.path, check_same_thread=False)
        con.execute("PRAGMA synchronous=NORMAL")
        last_prune = 0.0
        while True:
            done = self._stop.is_set()
            s_rows, e_rows = [], []
            try:
                while len(s_rows) + len(e_rows) < 2000:
                    kind, row = self._q.get_nowait()
                    (s_rows if kind == "s" else e_rows).append(row)
            except queue.Empty:
                pass
            try:
                if s_rows or e_rows:
                    with con:
                        if s_rows:
                            con.executemany(f"INSERT INTO samples({','.join(SAMPLE_COLS)}) VALUES({','.join('?' * len(SAMPLE_COLS))})", s_rows)
                        if e_rows:
                            con.executemany("INSERT INTO events(ts,kind,key,detail) VALUES(?,?,?,?)", e_rows)
                    self.written += len(s_rows) + len(e_rows)
                if time.time() - last_prune > 600:
                    now = time.time()
                    with con:
                        con.execute("DELETE FROM samples WHERE ts < ?", (now - self.retention_s,))
                        con.execute("DELETE FROM events WHERE ts < ?", (now - self.event_retention_s,))
                    last_prune = now
                self.rows = con.execute("SELECT COUNT(*) FROM samples").fetchone()[0] if (s_rows or self.rows == 0) else self.rows
            except sqlite3.Error as e:
                self.last_error = str(e)
            if done and self._q.empty():
                break
            if not (s_rows or e_rows):
                self._stop.wait(self.flush_s)
        con.close()

    # ---- reading (own read-only connection) -----------------------------------------------------
    def _ro(self) -> sqlite3.Connection:
        if self.path == ":memory:":
            raise RuntimeError("in-memory historian cannot be read from another connection")
        con = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, timeout=2)
        con.row_factory = sqlite3.Row
        return con

    def history(self, signal: str, seconds: float = 120.0, points: int = 120) -> dict:
        """Down-sampled series: ``points`` buckets over the last ``seconds`` with avg / min / max per bucket."""
        if signal not in SIGNALS:
            raise ValueError(f"unknown signal {signal!r}; one of {', '.join(SIGNALS)}")
        seconds = max(1.0, min(float(seconds), 86400.0))
        points = max(2, min(int(points), 1000))
        now = time.time()
        t0, width = now - seconds, seconds / points
        con = self._ro()
        try:
            rows = con.execute(f"SELECT CAST((ts - ?) / ? AS INTEGER) AS b, AVG({signal}) AS avg, MIN({signal}) AS lo, MAX({signal}) AS hi, COUNT(*) AS n "
                               "FROM samples WHERE ts >= ? GROUP BY b ORDER BY b", (t0, width, t0)).fetchall()
        finally:
            con.close()
        pts = [{"ts": round(t0 + (r["b"] + 0.5) * width, 3), "avg": r["avg"], "min": r["lo"], "max": r["hi"], "n": r["n"]}
               for r in rows if 0 <= r["b"] < points]
        return {"signal": signal, "from": t0, "to": now, "bucket_s": width, "points": pts}

    def events(self, kind: str | None = None, limit: int = 50, since: float | None = None) -> list[dict]:
        limit = max(1, min(int(limit), 500))
        q, args = "SELECT id, ts, kind, key, detail FROM events", []
        cond = []
        if kind:
            cond.append("kind = ?"), args.append(kind)
        if since is not None:
            cond.append("ts >= ?"), args.append(float(since))
        if cond:
            q += " WHERE " + " AND ".join(cond)
        q += " ORDER BY ts DESC, id DESC LIMIT ?"
        con = self._ro()
        try:
            rows = con.execute(q, (*args, limit)).fetchall()
        finally:
            con.close()
        return [{"id": r["id"], "ts": r["ts"], "kind": r["kind"], "key": r["key"], "detail": json.loads(r["detail"] or "{}")} for r in rows]

    def stats(self) -> dict:
        try:
            con = self._ro()
            try:
                n, lo, hi = con.execute("SELECT COUNT(*), MIN(ts), MAX(ts) FROM samples").fetchone()
                ev = con.execute("SELECT COUNT(*) FROM events").fetchone()[0]
            finally:
                con.close()
        except Exception as e:  # noqa: BLE001
            return {"path": self.path, "error": str(e)}
        size = Path(self.path).stat().st_size if Path(self.path).exists() else 0
        return {"path": self.path, "samples": n, "events": ev, "oldest": lo, "newest": hi, "bytes": size,
                "dropped": self.dropped, "queued": self._q.qsize(), "error": self.last_error}
