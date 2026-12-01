#!/usr/bin/env python3
"""Standalone SCPI/SMU service controlled over MQTT."""
from __future__ import annotations

import argparse
import math
import signal
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from battery_cycler.core.models import AppConfig, ConfigurationError, InstrumentError, TestStep
from battery_cycler.instruments.keithley2461 import ScpiClient, measure, setup, shutdown, configure_step
from battery_cycler.mqtt_transport import MqttBus, MqttDependencyError
from battery_cycler.service_config import load_ini, mqtt_settings, positive_float, positive_int, required, smu_id


@dataclass(frozen=True)
class SmuServiceConfig:
    device: AppConfig
    mqtt: object
    smu_id: str
    controller_timeout: float
    topic_root: str
    client_id: str


def _sigterm_to_interrupt(_signum, _frame) -> None:
    raise KeyboardInterrupt


def load_config(path: Path) -> SmuServiceConfig:
    parser = load_ini(path, ("mqtt", "smu"))
    values = parser["smu"]
    device = AppConfig(
        dev_address=required(values, "dev-address", path),
        dev_port=positive_int(values, "dev-port", path),
        in_dir=Path("."), out_dir=Path("."),
        sampling_time=positive_float(values, "sampling-time", path),
        voltage_compliance=positive_float(values, "voltage-compliance", path),
        current_compliance=positive_float(values, "current-compliance", path),
    )
    identity = smu_id(parser, "smu", path)
    root = f"smu/{identity}"
    return SmuServiceConfig(
        device, mqtt_settings(parser, path), identity,
        positive_float(values, "controller-timeout", path), root,
        values.get("client-id", f"battery-cycler-smu-{identity}"),
    )


def run(config: SmuServiceConfig) -> None:
    commands_topic = f"{config.topic_root}/commands"
    measurements_topic = f"{config.topic_root}/measurements"
    status_topic = f"{config.topic_root}/status"
    heartbeat_topic = f"test/{config.smu_id}/heartbeat"
    bus = MqttBus(config.mqtt, config.client_id, [commands_topic, heartbeat_topic])
    instrument = None
    mode: str | None = None
    tags: object | None = None
    has_tags = False
    phase_id: int | None = None
    sequence = 0
    run_id = uuid.uuid4().hex
    last_heartbeat = time.monotonic()
    next_sample = time.monotonic()
    try:
        # Do not connect to or enable the SMU until the broker is reachable.
        try:
            bus.connect()
        except Exception:
            # If the broker is unavailable at startup, still make a best-effort
            # local safe-off attempt in case a previous run left output enabled.
            offline_client = ScpiClient(
                config.device.dev_address, config.device.dev_port
            )
            try:
                offline_client.connect()
                shutdown(offline_client)
            except Exception as exc:
                offline_client.close()
                print(f"WARNING: offline safe shutdown failed: {exc}", file=sys.stderr)
            raise
        instrument = setup(config.device)
        if not bus.connected.is_set():
            raise ConnectionError("MQTT disconnected during SMU setup")
        bus.publish(status_topic, {"type": "ready", "smu_id": config.smu_id, "run_id": run_id})
        print(f"SMU {config.smu_id} ready; MQTT topics rooted at {config.topic_root}", file=sys.stderr)

        stopping = False
        while not stopping:
            if not bus.connected.is_set():
                raise ConnectionError("MQTT connection lost; switching SMU off")
            if mode is not None and time.monotonic() - last_heartbeat > config.controller_timeout:
                raise TimeoutError("Test manager heartbeat timed out; switching SMU off")

            item = bus.receive(0.05)
            if item is not None:
                topic, message = item
                if topic == heartbeat_topic:
                    last_heartbeat = time.monotonic()
                elif topic == commands_topic:
                    request_id = str(message.get("request_id", ""))
                    action = message.get("action")
                    if action == "configure":
                        requested_mode = str(message.get("mode", "")).upper()
                        if requested_mode not in {"CURR", "VOLT", "MEAS"}:
                            raise ValueError(f"Unsupported requested mode {requested_mode!r}")
                        source = None
                        compliance = None
                        if requested_mode != "MEAS":
                            source = float(message["source"])
                            compliance = float(message["compliance"])
                            if not math.isfinite(source):
                                raise ValueError("Source must be finite")
                            if not math.isfinite(compliance) or compliance <= 0:
                                raise ValueError("Compliance must be finite and > 0")
                        measurement_state = str(
                            message.get("measurement_state", requested_mode)
                        ).upper()
                        if measurement_state not in {"CURR", "VOLT", "MEAS", "CSWL", "VSWL"}:
                            raise ValueError(
                                f"Unsupported measurement state {measurement_state!r}"
                            )
                        step = TestStep(
                            duration=0.0,
                            mode=requested_mode,
                            source=source,
                            compliance=compliance,
                        )
                        applied = configure_step(instrument, config.device, step)
                        mode = measurement_state
                        if "tags" in message:
                            tags = message["tags"]
                            has_tags = True
                        phase_id = (
                            int(message["phase_id"])
                            if message.get("phase_id") is not None
                            else None
                        )
                        next_sample = time.monotonic() + config.device.sampling_time
                        bus.publish(status_topic, {
                            "type": "command_ack", "request_id": request_id,
                            "ok": True, "mode": mode, "sequence": sequence,
                            "applied_compliance": applied,
                            **({"tags": tags} if has_tags else {}),
                        })
                    elif action == "shutdown":
                        bus.publish(status_topic, {
                            "type": "command_ack", "request_id": request_id,
                            "ok": True, "sequence": sequence,
                        })
                        stopping = True
                    else:
                        bus.publish(status_topic, {
                            "type": "command_ack", "request_id": request_id,
                            "ok": False, "error": f"Unsupported action {action!r}",
                        })

            now = time.monotonic()
            if mode is not None and now >= next_sample:
                sample = measure(instrument, mode)
                sequence += 1
                measurement_message = {
                    "type": "measurement", "run_id": run_id,
                    "sequence": sequence, "idphase": phase_id,
                    "timestamp": time.time(),
                    "state": sample.state, "current": sample.current,
                    "voltage": sample.voltage,
                }
                if has_tags:
                    measurement_message["tags"] = tags
                bus.publish(measurements_topic, measurement_message)
                next_sample = now + config.device.sampling_time
    finally:
        # Local shutdown is attempted even when MQTT is disconnected.
        try:
            shutdown(instrument)
        finally:
            bus.close()


def main() -> int:
    signal.signal(signal.SIGTERM, _sigterm_to_interrupt)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("configs/smu.ini"))
    args = parser.parse_args()
    try:
        run(load_config(args.config))
        return 0
    except (ConfigurationError, InstrumentError, MqttDependencyError, OSError, ConnectionError, TimeoutError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
