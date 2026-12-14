"""MQTT telemetry publisher (paho) and an optional embedded broker (amqtt) so the demo needs nothing installed.

Topics, with prefix ``vsf/line1`` (configurable):

    <prefix>/status           retained "online" / "offline" (Last Will), QoS 1
    <prefix>/state            retained JSON when the PLC state or fault code changes, QoS 1
    <prefix>/telemetry        JSON at 2 Hz with the key signals and the I/O image, QoS 0
    <prefix>/production       retained JSON when the bin counts or OEE change, QoS 1
    <prefix>/events/item      one JSON per sorted item, QoS 1
    <prefix>/events/alarm     alarm raised / cleared / acknowledged, QoS 1
    <prefix>/events/anomaly   anomaly detector raised / cleared, QoS 1

Publishing is fire-and-forget from the telemetry thread; paho queues and reconnects on its own thread.
"""
from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
from urllib.parse import urlparse

import paho.mqtt.client as mqtt


def parse_url(url: str) -> tuple[str, int]:
    u = urlparse(url if "://" in url else f"mqtt://{url}")
    return u.hostname or "127.0.0.1", u.port or 1883


class EmbeddedBroker:
    """amqtt broker on loopback in its own thread. Anonymous, no TLS: a local demo, not a production broker."""

    def __init__(self, host: str = "127.0.0.1", port: int = 1883) -> None:
        self.host, self.port = host, port
        self.error: str | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop: asyncio.Event | None = None
        self._ready = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self, timeout: float = 20.0) -> None:
        self._thread = threading.Thread(target=lambda: asyncio.run(self._main()), name="mqtt-broker", daemon=True)
        self._thread.start()
        if not self._ready.wait(timeout) or self.error:
            raise RuntimeError(f"embedded MQTT broker did not start: {self.error or 'timeout'}")

    def stop(self) -> None:
        if self._loop and self._stop:
            self._loop.call_soon_threadsafe(self._stop.set)
        if self._thread:
            self._thread.join(8)

    async def _main(self) -> None:
        import logging
        for n in ("amqtt", "transitions"):
            logging.getLogger(n).setLevel(logging.ERROR)
        try:
            from amqtt.broker import Broker
            self._loop, self._stop = asyncio.get_running_loop(), asyncio.Event()
            cfg = {"listeners": {"default": {"type": "tcp", "bind": f"{self.host}:{self.port}"}}, "sys_interval": 0,
                   "auth": {"allow-anonymous": True, "plugins": ["auth_anonymous"]}, "topic-check": {"enabled": False}}
            broker = Broker(cfg)
            await broker.start()
            self._ready.set()
            await self._stop.wait()
            await broker.shutdown()
        except Exception as e:  # noqa: BLE001
            self.error = f"{type(e).__name__}: {e}"
            self._ready.set()


def wait_port(host: str, port: int, timeout: float = 10.0) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        try:
            with socket.create_connection((host, port), timeout=0.5):
                return True
        except OSError:
            time.sleep(0.1)
    return False


class MqttPublisher:
    def __init__(self, host: str, port: int, prefix: str = "vsf/line1", embedded: bool = False) -> None:
        self.host, self.port, self.prefix, self.embedded = host, port, prefix.rstrip("/"), embedded
        self.url = f"mqtt://{host}:{port}"
        self.published = 0
        self.connected = False
        self.error: str | None = None
        self._broker = EmbeddedBroker(host, port) if embedded else None
        self._client: mqtt.Client | None = None

    def start(self) -> None:
        if self._broker:
            self._broker.start()
        if not wait_port(self.host, self.port, 10):
            raise RuntimeError(f"MQTT broker {self.url} is not reachable")
        c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"vsf-{int(time.time())}")
        c.will_set(f"{self.prefix}/status", "offline", qos=1, retain=True)
        c.on_connect = self._on_connect
        c.on_disconnect = lambda *a, **k: setattr(self, "connected", False)
        c.reconnect_delay_set(1, 10)
        c.connect_async(self.host, self.port, keepalive=30)
        c.loop_start()
        self._client = c

    def _on_connect(self, client, userdata, flags, rc, props=None) -> None:
        self.connected = not getattr(rc, "is_failure", rc != 0)
        if self.connected:
            client.publish(f"{self.prefix}/status", "online", qos=1, retain=True)

    def stop(self) -> None:
        if self._client:
            try:
                self._client.publish(f"{self.prefix}/status", "offline", qos=1, retain=True).wait_for_publish(1.0)
            except Exception:  # noqa: BLE001
                pass
            self._client.loop_stop()
            self._client.disconnect()
        if self._broker:
            self._broker.stop()

    def publish(self, topic: str, payload: dict | str, qos: int = 0, retain: bool = False) -> None:
        if not self._client:
            return
        data = payload if isinstance(payload, str) else json.dumps(payload, separators=(",", ":"), allow_nan=False, default=str)
        self._client.publish(f"{self.prefix}/{topic}", data, qos=qos, retain=retain)
        self.published += 1

    def status(self) -> dict:
        return {"url": self.url, "prefix": self.prefix, "connected": self.connected, "published": self.published,
                "embedded": self.embedded, "error": self.error or (self._broker.error if self._broker else None)}
