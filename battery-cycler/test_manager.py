#!/usr/bin/env python3
"""Standalone test sequencer. Instrument control and data logging use MQTT."""
from __future__ import annotations

import argparse
import json
import signal
import sys
import threading
import time
import uuid
from dataclasses import dataclass, replace
from pathlib import Path

from battery_cycler.core.models import AppConfig, ConfigurationError, InstrumentError, Measurement
from battery_cycler.core.runner import run_step
from battery_cycler.mqtt_transport import MqttBus, MqttDependencyError
from battery_cycler.profiles.parser import input_parsing
from battery_cycler.service_config import load_ini, mqtt_settings, positive_float, required, smu_id


@dataclass(frozen=True)
class TestServiceConfig:
    app: AppConfig
    mqtt: object
    smu_id: str
    steps_file: Path
    heartbeat_interval: float
    startup_timeout: float
    command_timeout: float
    client_id: str
    tags: object | None = None
    has_tags: bool = False


class MqttSmu:
    def __init__(self, config: TestServiceConfig, bus: MqttBus):
        self.config = config
        self.bus = bus
        self.status_topic = f"smu/{config.smu_id}/status"
        self.commands_topic = f"smu/{config.smu_id}/commands"
        self.measurements_topic = f"smu/{config.smu_id}/measurements"
        self.sequence = 0
        self.phase_id: int | None = None

    def _request(self, payload: dict, timeout: float | None = None) -> dict:
        request_id = uuid.uuid4().hex
        self.bus.publish(self.commands_topic, {**payload, "request_id": request_id})
        deadline = time.monotonic() + (timeout or self.config.command_timeout)
        while time.monotonic() < deadline:
            item = self.bus.receive(min(0.25, deadline - time.monotonic()))
            if item is None:
                continue
            topic, message = item
            if topic == self.status_topic and message.get("type") == "command_ack" and message.get("request_id") == request_id:
                if not message.get("ok"):
                    raise InstrumentError(str(message.get("error", "SMU command failed")))
                return message
        raise TimeoutError(f"Timed out waiting for SMU command {payload.get('action')!r}")

    def wait_ready(self) -> None:
        deadline = time.monotonic() + self.config.startup_timeout
        while time.monotonic() < deadline:
            item = self.bus.receive(min(0.25, deadline - time.monotonic()))
            if item is None:
                continue
            topic, message = item
            if topic == self.status_topic and message.get("type") == "ready":
                return
        raise TimeoutError(f"SMU {self.config.smu_id} did not become ready")

    def configure_step(
        self, config: AppConfig, step, measurement_state: str | None = None
    ) -> float | None:
        request = {"action": "configure", "mode": step.mode, "phase_id": self.phase_id}
        request["measurement_state"] = measurement_state or step.mode
        if self.config.has_tags:
            request["tags"] = self.config.tags
        if step.mode != "MEAS":
            request.update(source=step.source, compliance=step.compliance)
        ack = self._request(request)
        self.sequence = max(self.sequence, int(ack.get("sequence", 0)))
        applied = ack.get("applied_compliance")
        return float(applied) if applied is not None else None

    def measure(self, mode: str) -> Measurement:
        deadline = time.monotonic() + self.config.command_timeout
        while time.monotonic() < deadline:
            item = self.bus.receive(min(0.25, deadline - time.monotonic()))
            if item is None:
                continue
            topic, message = item
            if topic != self.measurements_topic or message.get("type") != "measurement":
                continue
            sequence = int(message.get("sequence", 0))
            if sequence <= self.sequence:
                continue
            self.sequence = sequence
            valid_states = {mode}
            if mode == "VOLT":
                valid_states.add("ILIM")
            elif mode == "CURR":
                valid_states.add("VLIM")
            if message.get("state") not in valid_states:
                continue
            return Measurement(
                current=float(message["current"]),
                voltage=float(message["voltage"]),
                state=str(message["state"]),
            )
        raise TimeoutError(f"Timed out waiting for {mode} measurement")


def _sigterm_to_interrupt(_signum, _frame) -> None:
    raise KeyboardInterrupt


def _parse_tags(value: str) -> object:
    def reject_non_json_constant(constant: str):
        raise ValueError(f"{constant} is not valid JSON")

    try:
        return json.loads(value, parse_constant=reject_non_json_constant)
    except (json.JSONDecodeError, ValueError) as exc:
        raise argparse.ArgumentTypeError(f"--tags must be valid JSON: {exc}") from exc


def load_config(
    path: Path, step_file_override: Path | None = None
) -> TestServiceConfig:
    parser = load_ini(path, ("mqtt", "test"))
    values = parser["test"]
    app = AppConfig(
        dev_address="mqtt-managed", dev_port=1,
        in_dir=Path("."), out_dir=Path("."),
        sampling_time=positive_float(values, "sampling-time", path),
        voltage_compliance=positive_float(values, "voltage-compliance", path),
        current_compliance=positive_float(values, "current-compliance", path),
    )
    identity = smu_id(parser, "test", path)
    return TestServiceConfig(
        app, mqtt_settings(parser, path), identity,
        Path(
            step_file_override
            if step_file_override is not None
            else required(values, "steps-file", path)
        ).expanduser(),
        positive_float(values, "heartbeat-interval", path),
        positive_float(values, "startup-timeout", path),
        positive_float(values, "command-timeout", path),
        values.get("client-id", f"battery-cycler-test-{identity}"),
    )


def run(config: TestServiceConfig) -> None:
    identity = config.smu_id
    status_topic = f"smu/{identity}/status"
    measurements_topic = f"smu/{identity}/measurements"
    heartbeat_topic = f"test/{identity}/heartbeat"
    bus = MqttBus(config.mqtt, config.client_id, [status_topic, measurements_topic])
    stop_heartbeat = threading.Event()
    heartbeat_error: list[Exception] = []

    def publish_heartbeat() -> None:
        while not stop_heartbeat.wait(config.heartbeat_interval):
            try:
                bus.publish(heartbeat_topic, {"timestamp": time.time()})
            except Exception as exc:
                heartbeat_error.append(exc)
                return

    smu = MqttSmu(config, bus)
    shutdown_sent = False
    try:
        steps = input_parsing(config.steps_file)
        bus.connect()
        bus.publish(heartbeat_topic, {"timestamp": time.time()})
        heartbeat_thread = threading.Thread(target=publish_heartbeat, daemon=True)
        heartbeat_thread.start()
        smu.wait_ready()
        run_started_at = time.monotonic()
        for phase_id, step in enumerate(steps, start=1):
            if step.mode == "STOP":
                print(f"Step {phase_id}: STOP requested", file=sys.stderr)
                break
            smu.phase_id = phase_id
            run_step(
                smu, None, None, config.app, step, phase_id, run_started_at,
                emit_console=False,
            )
        smu._request({"action": "shutdown"})
        shutdown_sent = True
    finally:
        stop_heartbeat.set()
        if "heartbeat_thread" in locals():
            heartbeat_thread.join(timeout=config.heartbeat_interval + 0.5)
        if not shutdown_sent and bus.connected.is_set():
            try:
                smu._request({"action": "shutdown"}, timeout=2)
            except Exception as exc:
                print(f"WARNING: unable to request SMU shutdown: {exc}", file=sys.stderr)
        bus.close()
    if heartbeat_error:
        raise ConnectionError(f"MQTT heartbeat failed: {heartbeat_error[0]}")


def main() -> int:
    signal.signal(signal.SIGTERM, _sigterm_to_interrupt)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("configs/test.ini"))
    parser.add_argument(
        "--step-file", type=Path,
        help="override the profile CSV path from the test INI",
    )
    parser.add_argument(
        "--tags", type=_parse_tags,
        default=argparse.SUPPRESS,
        help="free-form JSON value attached to test commands and measurements",
    )
    args = parser.parse_args()
    try:
        config = load_config(args.config, args.step_file)
        if hasattr(args, "tags"):
            config = replace(config, tags=args.tags, has_tags=True)
        run(config)
        return 0
    except (ConfigurationError, InstrumentError, MqttDependencyError, OSError, ConnectionError, TimeoutError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130)
