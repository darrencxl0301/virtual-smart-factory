"""Minimal Modbus TCP slave that exposes the plant's register table to a PLC master.

Why hand-rolled: pymodbus 3.16 deprecates its classic datastore, and the plant needs
(a) direct in-process access to its own tables and (b) per-write timestamps for latency
evidence. The wire protocol subset implemented here is FC 1,2,3,4,5,6,15,16.
Only this module speaks Modbus on the plant side; plant/ stays network-free.
"""
from __future__ import annotations

import asyncio
import struct
import threading
import time
from collections import deque


class RegisterTable:
    """Thread-safe coil / discrete-input / holding / input register storage."""

    def __init__(self, size: int = 64) -> None:
        self.coils = [False] * size
        self.di = [False] * size
        self.hr = [0] * size
        self.ir = [0] * size
        self._cv = threading.Condition()
        # (perf_counter_ns, kind, address, value) for every master write
        self.write_log: deque[tuple[int, str, int, int]] = deque(maxlen=200_000)

    # --- plant-side API -------------------------------------------------
    def set_di(self, addr: int, value: bool) -> None:
        with self._cv:
            self.di[addr] = bool(value)

    def set_ir(self, addr: int, value: int) -> None:
        with self._cv:
            self.ir[addr] = int(value) & 0xFFFF

    def get_coil(self, addr: int) -> bool:
        with self._cv:
            return self.coils[addr]

    def get_hr(self, addr: int) -> int:
        with self._cv:
            return self.hr[addr]

    def wait_for_write(self, kind: str, addr: int, value: int, since_ns: int, timeout: float) -> int | None:
        """Return perf_counter_ns of the first master write of `value` to kind[addr] after since_ns."""
        deadline = time.monotonic() + timeout
        with self._cv:
            while True:
                for t, k, a, v in self.write_log:
                    if t >= since_ns and k == kind and a == addr and v == int(value):
                        return t
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._cv.wait(min(remaining, 0.01))

    # --- server-side (called from the asyncio thread) ---------------------
    def _read(self, kind: str, addr: int, qty: int):
        arr = {"co": self.coils, "di": self.di, "hr": self.hr, "ir": self.ir}[kind]
        if addr < 0 or qty < 1 or addr + qty > len(arr):
            return None
        with self._cv:
            return list(arr[addr:addr + qty])

    def _write(self, kind: str, addr: int, values: list) -> bool:
        arr = {"co": self.coils, "hr": self.hr}[kind]
        if addr < 0 or addr + len(values) > len(arr):
            return False
        t = time.perf_counter_ns()
        with self._cv:
            for i, v in enumerate(values):
                arr[addr + i] = bool(v) if kind == "co" else int(v) & 0xFFFF
                self.write_log.append((t, kind, addr + i, int(v)))
            self._cv.notify_all()
        return True


def _pack_bits(bits: list[bool]) -> bytes:
    out = bytearray((len(bits) + 7) // 8)
    for i, b in enumerate(bits):
        if b:
            out[i // 8] |= 1 << (i % 8)
    return bytes(out)


def _unpack_bits(data: bytes, qty: int) -> list[bool]:
    return [bool(data[i // 8] >> (i % 8) & 1) for i in range(qty)]


def _handle_pdu(table: RegisterTable, pdu: bytes) -> bytes:
    fc = pdu[0]

    def exc(code: int) -> bytes:
        return bytes([fc | 0x80, code])

    try:
        if fc in (1, 2, 3, 4):
            addr, qty = struct.unpack(">HH", pdu[1:5])
            kind = {1: "co", 2: "di", 3: "hr", 4: "ir"}[fc]
            vals = table._read(kind, addr, qty)
            if vals is None:
                return exc(2)
            if fc in (1, 2):
                data = _pack_bits(vals)
                return bytes([fc, len(data)]) + data
            return bytes([fc, qty * 2]) + b"".join(struct.pack(">H", v) for v in vals)
        if fc == 5:
            addr, val = struct.unpack(">HH", pdu[1:5])
            if val not in (0x0000, 0xFF00):
                return exc(3)
            return pdu[:5] if table._write("co", addr, [val == 0xFF00]) else exc(2)
        if fc == 6:
            addr, val = struct.unpack(">HH", pdu[1:5])
            return pdu[:5] if table._write("hr", addr, [val]) else exc(2)
        if fc == 15:
            addr, qty, nbytes = struct.unpack(">HHB", pdu[1:6])
            bits = _unpack_bits(pdu[6:6 + nbytes], qty)
            return bytes([fc]) + struct.pack(">HH", addr, qty) if table._write("co", addr, bits) else exc(2)
        if fc == 16:
            addr, qty, nbytes = struct.unpack(">HHB", pdu[1:6])
            regs = list(struct.unpack(f">{qty}H", pdu[6:6 + qty * 2]))
            return bytes([fc]) + struct.pack(">HH", addr, qty) if table._write("hr", addr, regs) else exc(2)
        return exc(1)
    except (struct.error, IndexError):
        return exc(3)


class RegisterServer:
    """Runs the slave on its own thread + event loop so the plant can stay synchronous."""

    def __init__(self, table: RegisterTable, host: str = "127.0.0.1", port: int = 5021) -> None:
        self.table, self.host, self.port = table, host, port
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self.connections = 0          # total accepted since start
        self.active = 0               # currently open
        self.last_request = 0.0       # time.monotonic() of the last request served
        self.paused = False           # fault injection: drop every connection and refuse new ones

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self.paused:
            writer.close()
            return
        self.connections += 1
        self.active += 1
        try:
            while True:
                hdr = await reader.readexactly(7)
                tid, pid, length, unit = struct.unpack(">HHHB", hdr)
                pdu = await reader.readexactly(length - 1)
                if self.paused:
                    break
                rsp = _handle_pdu(self.table, pdu)
                self.last_request = time.monotonic()
                writer.write(struct.pack(">HHHB", tid, pid, len(rsp) + 1, unit) + rsp)
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            self.active -= 1
            writer.close()

    def _run(self) -> None:
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        server = self._loop.run_until_complete(asyncio.start_server(self._client, self.host, self.port))
        self._ready.set()
        try:
            self._loop.run_forever()
        finally:
            server.close()
            self._loop.run_until_complete(server.wait_closed())
            self._loop.close()

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="register-server", daemon=True)
        self._thread.start()
        if not self._ready.wait(5):
            raise RuntimeError("register server failed to start")

    def stop(self) -> None:
        if self._loop:
            self._loop.call_soon_threadsafe(self._loop.stop)
        if self._thread:
            self._thread.join(timeout=5)
