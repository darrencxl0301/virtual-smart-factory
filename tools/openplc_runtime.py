"""Shared helpers: drive an OpenPLC Runtime v4 process (start/stop, REST login, upload, start PLC)."""
from __future__ import annotations

import hashlib
import os
import signal
import socket
import ssl
import subprocess
import time
from pathlib import Path

import requests
import urllib3
from requests.adapters import HTTPAdapter

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)  # TLS is pinned by fingerprint below

API = "https://127.0.0.1:8443/api"
TEST_CREDS = ("vsf", "vsf-p0-Passw0rd!")  # throwaway account on a local, disposable runtime instance


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


class Pinned(HTTPAdapter):
    """Loopback runtime uses a self-signed cert: pin its SHA-256 fingerprint instead of trusting blindly."""

    def __init__(self, fingerprint: str, **kw):
        self._fp = fingerprint
        super().__init__(**kw)

    def init_poolmanager(self, *a, **kw):
        kw["assert_fingerprint"] = self._fp
        super().init_poolmanager(*a, **kw)


class Runtime:
    def __init__(self, runtime_dir: Path, logfile: Path):
        self.dir, self.logfile, self.proc, self.s, self.token = runtime_dir, logfile, None, None, None

    def start(self) -> None:
        log("starting OpenPLC runtime (start_openplc.sh)")
        self.proc = subprocess.Popen(["bash", "./start_openplc.sh"], cwd=self.dir, stdout=open(self.logfile, "ab"),
                                     stderr=subprocess.STDOUT, start_new_session=True)
        for _ in range(120):
            try:
                with socket.create_connection(("127.0.0.1", 8443), timeout=1):
                    break
            except OSError:
                time.sleep(0.5)
        else:
            raise RuntimeError("runtime API did not come up on :8443 (see runtime log)")
        pem = ssl.get_server_certificate(("127.0.0.1", 8443))
        fp = hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest()
        self.s = requests.Session()
        self.s.trust_env = False  # loopback must not go through the sandbox proxy
        self.s.verify = False
        self.s.mount("https://", Pinned(fp))
        for _ in range(60):
            try:
                # /api/ping needs a JWT on v4.4.1: 401 still proves the API server is up
                if self.s.get(f"{API}/ping", timeout=2).status_code in (200, 401):
                    return
            except requests.RequestException:
                pass
            time.sleep(0.5)
        raise RuntimeError("runtime /api/ping never answered")

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            os.killpg(os.getpgid(self.proc.pid), signal.SIGTERM)
            try:
                self.proc.wait(15)
            except subprocess.TimeoutExpired:
                os.killpg(os.getpgid(self.proc.pid), signal.SIGKILL)
        self.proc = None

    def login(self, user: str, pw: str) -> None:
        r = self.s.post(f"{API}/create-user", json={"username": user, "password": pw, "role": "admin"}, timeout=10)
        if r.status_code not in (201, 401, 409):
            raise RuntimeError(f"create-user: {r.status_code} {r.text[:200]}")
        r = self.s.post(f"{API}/login", json={"username": user, "password": pw}, timeout=10)
        r.raise_for_status()
        self.token = r.json()["access_token"]
        self.s.headers["Authorization"] = f"Bearer {self.token}"

    def upload_and_wait(self, zip_path: Path, timeout: int = 420) -> dict:
        with open(zip_path, "rb") as f:
            r = self.s.post(f"{API}/upload-file", files={"file": ("program.zip", f, "application/zip")}, timeout=60)
        log(f"upload -> {r.status_code} {r.text[:120]}")
        t0, last = time.time(), None
        while time.time() - t0 < timeout:
            st = self.s.get(f"{API}/compilation-status", timeout=10).json()
            if st["status"] != last:
                log(f"compile status: {st['status']} ({time.time() - t0:.0f}s)")
                last = st["status"]
            if st["status"] in ("SUCCESS", "FAILED"):
                return st
            time.sleep(1)
        raise RuntimeError("compilation timed out")

    def plc_status(self) -> str:
        r = self.s.get(f"{API}/status", timeout=5)
        try:
            return str(r.json().get("status", r.json()))
        except ValueError:
            return r.text.strip()

    def start_plc(self) -> None:
        self.s.get(f"{API}/start-plc", timeout=20)
        for _ in range(60):
            if "RUNNING" in self.plc_status().upper():
                return
            time.sleep(0.5)
        raise RuntimeError(f"PLC never reached RUNNING (status={self.plc_status()})")

    def stop_plc(self) -> None:
        self.s.get(f"{API}/stop-plc", timeout=20)


def wait_until(pred, timeout=3.0, step=0.002) -> float | None:
    t0 = time.perf_counter()
    while time.perf_counter() - t0 < timeout:
        if pred():
            return time.perf_counter() - t0
        time.sleep(step)
    return None


