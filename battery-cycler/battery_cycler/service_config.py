"""INI helpers for standalone MQTT services."""
from __future__ import annotations

import configparser
import math
from pathlib import Path

from battery_cycler.core.models import ConfigurationError
from battery_cycler.mqtt_transport import MqttSettings


def load_ini(path: Path, sections: tuple[str, ...]) -> configparser.ConfigParser:
    parser = configparser.ConfigParser(interpolation=None)
    try:
        loaded = parser.read(path.expanduser(), encoding="utf-8")
    except (OSError, configparser.Error) as exc:
        raise ConfigurationError(f"Unable to read {path}: {exc}") from exc
    if not loaded:
        raise ConfigurationError(f"Configuration file not found: {path}")
    for section in sections:
        if section not in parser:
            raise ConfigurationError(f"{path}: missing [{section}] section")
    return parser


def required(values: configparser.SectionProxy, key: str, path: Path) -> str:
    value = values.get(key, "").strip()
    if not value:
        raise ConfigurationError(f"{path}: missing required setting {key!r}")
    return value


def positive_float(values: configparser.SectionProxy, key: str, path: Path) -> float:
    try:
        result = values.getfloat(key)
    except (ValueError, configparser.Error) as exc:
        raise ConfigurationError(f"{path}: {key!r} must be numeric") from exc
    if not math.isfinite(result) or result <= 0:
        raise ConfigurationError(f"{path}: {key!r} must be finite and > 0")
    return result


def positive_int(values: configparser.SectionProxy, key: str, path: Path) -> int:
    try:
        result = values.getint(key)
    except (ValueError, configparser.Error) as exc:
        raise ConfigurationError(f"{path}: {key!r} must be an integer") from exc
    if result <= 0:
        raise ConfigurationError(f"{path}: {key!r} must be > 0")
    return result


def mqtt_settings(parser: configparser.ConfigParser, path: Path) -> MqttSettings:
    values = parser["mqtt"]
    try:
        port = values.getint("port", 1883)
        server_timeout = values.getfloat(
            "mqtt-timeout", values.getfloat("keepalive", 15)
        )
        connect_timeout = values.getfloat("connect-timeout", 10)
    except (ValueError, configparser.Error) as exc:
        raise ConfigurationError(f"{path}: invalid MQTT numeric setting: {exc}") from exc
    if (not 1 <= port <= 65535 or not math.isfinite(server_timeout)
            or server_timeout <= 0 or not math.isfinite(connect_timeout)
            or connect_timeout <= 0):
        raise ConfigurationError(f"{path}: invalid MQTT port or timeout setting")
    return MqttSettings(
        host=required(values, "host", path),
        port=port,
        keepalive=max(1, min(int(server_timeout), 60)),
        connect_timeout=connect_timeout,
        server_timeout=server_timeout,
        username=values.get("username", "").strip() or None,
        password=values.get("password", "") or None,
    )


def smu_id(parser: configparser.ConfigParser, section: str, path: Path) -> str:
    return validate_smu_id(required(parser[section], "smu-id", path), path)


def validate_smu_id(value: str, path: Path) -> str:
    value = value.strip()
    if not value.isdigit() or not 1 <= len(value) <= 8:
        raise ConfigurationError(f"{path}: 'smu-id' must contain 1 to 8 digits")
    return value
