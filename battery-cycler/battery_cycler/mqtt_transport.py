"""Small Paho MQTT wrapper shared by the three standalone services."""
from __future__ import annotations

import json
import queue
import threading
from dataclasses import dataclass
from typing import Any

try:
    import paho.mqtt.client as mqtt
except ImportError:  # pragma: no cover - depends on installation
    mqtt = None


class MqttDependencyError(RuntimeError):
    """Raised when the optional MQTT runtime dependency is not installed."""


@dataclass(frozen=True)
class MqttSettings:
    host: str
    port: int
    keepalive: int
    connect_timeout: float
    server_timeout: float
    username: str | None = None
    password: str | None = None


class MqttBus:
    def __init__(self, settings: MqttSettings, client_id: str, subscriptions: list[str]):
        if mqtt is None:
            raise MqttDependencyError(
                "MQTT services require paho-mqtt; install it with "
                "python -m pip install -r requirements.txt"
            )
        self.settings = settings
        self.subscriptions = subscriptions
        self.messages: queue.Queue[tuple[str, dict[str, Any]]] = queue.Queue()
        self.connected = threading.Event()
        self.client = mqtt.Client(
            callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
            client_id=client_id,
            protocol=mqtt.MQTTv311,
        )
        if settings.username:
            self.client.username_pw_set(settings.username, settings.password or "")
        self.client.on_connect = self._on_connect
        self.client.on_disconnect = self._on_disconnect
        self.client.on_message = self._on_message

    def _on_connect(self, client, _userdata, _flags, reason_code, _properties):
        if reason_code.is_failure:
            self.connected.clear()
            return
        self.connected.set()
        for topic in self.subscriptions:
            client.subscribe(topic, qos=1)

    def _on_disconnect(self, _client, _userdata, _flags, _reason_code, _properties):
        self.connected.clear()

    def _on_message(self, _client, _userdata, message):
        try:
            payload = json.loads(message.payload.decode("utf-8"))
            if isinstance(payload, dict):
                self.messages.put((message.topic, payload))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return

    def connect(self) -> None:
        self.client.socket_timeout = self.settings.connect_timeout
        self.client.connect(
            self.settings.host, self.settings.port, self.settings.keepalive
        )
        self.client.loop_start()
        if not self.connected.wait(self.settings.connect_timeout):
            self.close()
            raise TimeoutError("MQTT broker connection timed out")

    def publish(self, topic: str, payload: dict[str, Any], qos: int = 1) -> None:
        if not self.connected.is_set():
            raise ConnectionError("MQTT broker is disconnected")
        result = self.client.publish(
            topic,
            json.dumps(payload, separators=(",", ":"), allow_nan=False),
            qos=qos,
        )
        if result.rc != mqtt.MQTT_ERR_SUCCESS:
            raise ConnectionError(f"Unable to publish MQTT message (code {result.rc})")
        if qos > 0:
            try:
                result.wait_for_publish(timeout=self.settings.server_timeout)
            except RuntimeError as exc:
                raise TimeoutError("MQTT broker did not acknowledge a published message") from exc
            if not result.is_published():
                raise TimeoutError("MQTT broker publish acknowledgement timed out")

    def receive(self, timeout: float) -> tuple[str, dict[str, Any]] | None:
        try:
            return self.messages.get(timeout=timeout)
        except queue.Empty:
            if not self.connected.is_set():
                raise ConnectionError("MQTT broker connection was lost")
            return None

    def close(self) -> None:
        try:
            self.client.disconnect()
        finally:
            self.client.loop_stop()
            self.connected.clear()
