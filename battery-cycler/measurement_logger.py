#!/usr/bin/env python3
"""Append measurements from the SMU MQTT topic to a CSV file."""
from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import tempfile
import time
from pathlib import Path

from battery_cycler.core.models import ConfigurationError, OUTPUT_COLUMNS
from battery_cycler.mqtt_transport import MqttBus, MqttDependencyError
from battery_cycler.service_config import (
    load_ini, mqtt_settings, required, smu_id, validate_smu_id,
)

LOGGER_COLUMNS = (*OUTPUT_COLUMNS, "tags")


def prepare_output_file(output: Path) -> None:
    """Create the logger schema, or migrate the previous five-column CSV."""
    if not output.exists() or output.stat().st_size == 0:
        return
    with output.open("r", encoding="utf-8", newline="") as stream:
        rows = list(csv.reader(stream))
    header = tuple(rows[0]) if rows else ()
    if header == LOGGER_COLUMNS:
        return
    if header != OUTPUT_COLUMNS:
        raise ConfigurationError(
            f"{output}: unsupported CSV header; expected "
            f"{','.join(LOGGER_COLUMNS)}"
        )
    if any(len(row) != len(OUTPUT_COLUMNS) for row in rows[1:]):
        raise ConfigurationError(f"{output}: malformed legacy CSV row")

    file_mode = output.stat().st_mode
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", newline="", dir=output.parent,
            prefix=f".{output.name}.", suffix=".tmp", delete=False,
        ) as temporary:
            temporary_path = Path(temporary.name)
            writer = csv.writer(temporary)
            writer.writerow(LOGGER_COLUMNS)
            for row in rows[1:]:
                writer.writerow((*row, ""))
            temporary.flush()
            os.fsync(temporary.fileno())
        os.chmod(temporary_path, file_mode & 0o777)
        os.replace(temporary_path, output)
    finally:
        if temporary_path is not None and temporary_path.exists():
            temporary_path.unlink()


def run(
    path: Path,
    smu_id_override: str | None = None,
    output_file_override: Path | None = None,
) -> None:
    parser = load_ini(path, ("mqtt", "logger"))
    values = parser["logger"]
    smu_id = (
        validate_smu_id(smu_id_override, path)
        if smu_id_override is not None
        else smu_id(parser, "logger", path)
    )
    if output_file_override is not None:
        output = output_file_override.expanduser()
        if not output.is_absolute():
            output = (Path.cwd() / output).resolve()
    else:
        output = Path(required(values, "output-file", path)).expanduser()
        if not output.is_absolute():
            output = (path.expanduser().resolve().parent / output).resolve()
    topic = f"smu/{smu_id}/measurements"
    client_id = values.get("client-id", f"battery-cycler-logger-{smu_id}")
    bus = MqttBus(mqtt_settings(parser, path), client_id, [topic])
    try:
        bus.connect()
        output.parent.mkdir(parents=True, exist_ok=True)
        prepare_output_file(output)
        with output.open("a", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream)
            if output.stat().st_size == 0:
                writer.writerow(LOGGER_COLUMNS)
                stream.flush()
            recently_seen: set[tuple[str, int]] = set()
            print(f"Logging {topic} to {output}", file=sys.stderr)
            while True:
                try:
                    item = bus.receive(1.0)
                except ConnectionError as exc:
                    print(f"MQTT connection interrupted; reconnecting: {exc}", file=sys.stderr)
                    time.sleep(0.5)
                    continue
                if item is None:
                    continue
                received_topic, message = item
                if received_topic != topic or message.get("type") != "measurement":
                    continue
                try:
                    run_id = str(message["run_id"])
                    sequence = int(message["sequence"])
                    row = (
                        f"{float(message['timestamp']):.3f}",
                        int(message["idphase"]) if message.get("idphase") is not None else "",
                        str(message["state"]),
                        f"{float(message['current']):.12g}",
                        f"{float(message['voltage']):.12g}",
                        json.dumps(
                            message["tags"], separators=(",", ":"),
                            ensure_ascii=False, allow_nan=False,
                        )
                        if "tags" in message else "",
                    )
                except (KeyError, TypeError, ValueError) as exc:
                    print(f"Ignoring invalid measurement: {exc}", file=sys.stderr)
                    continue
                key = (run_id, sequence)
                if key in recently_seen:
                    continue
                recently_seen.add(key)
                if len(recently_seen) > 10000:
                    recently_seen.clear()
                    recently_seen.add(key)
                writer.writerow(row)
                stream.flush()
    finally:
        bus.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("configs/logger.ini"))
    parser.add_argument(
        "--smu-id",
        help="override the SMU topic ID from the logger INI",
    )
    parser.add_argument(
        "--output-file", type=Path,
        help="override the measurement CSV path from the logger INI",
    )
    args = parser.parse_args()
    try:
        run(args.config, args.smu_id, args.output_file)
        return 0
    except (ConfigurationError, MqttDependencyError, OSError, ConnectionError, TimeoutError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130)
