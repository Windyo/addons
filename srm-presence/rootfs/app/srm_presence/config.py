"""Add-on options: loading and validation (the Supervisor validates too; this is the second line)."""
import json
import logging
from dataclasses import dataclass
from typing import Any

log = logging.getLogger("srm_presence")

REMOVED_OPTIONS = ("devices", "expose_all_clients")


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Options:
    host: str
    port: int
    https: bool
    verify_ssl: bool
    username: str = ""
    password: str = ""
    poll_interval: int = 15
    away_after: int = 300
    blind_after: int = 60
    probe: bool = True
    log_level: str = "info"
    mqtt_host: str = "core-mosquitto"
    mqtt_port: int = 1883
    mqtt_username: str = ""
    mqtt_password: str = ""


def _get(raw: dict[str, Any], key: str, kind: type) -> Any:
    if key not in raw:
        raise ConfigError(f"option '{key}' is missing")
    value = raw[key]
    if not isinstance(value, kind) or (kind is int and isinstance(value, bool)):
        raise ConfigError(f"option '{key}' must be of type {kind.__name__}")
    return value


def _int_range(raw: dict[str, Any], key: str, low: int, high: int) -> int:
    value = _get(raw, key, int)
    if not low <= value <= high:
        raise ConfigError(f"option '{key}' must be between {low} and {high}")
    return value


def parse(raw: Any) -> Options:
    if not isinstance(raw, dict):
        raise ConfigError("options must be a JSON object")
    host = _get(raw, "host", str).strip()
    if not host:
        raise ConfigError("option 'host' must not be empty")
    poll = _int_range(raw, "poll_interval", 5, 300)
    away = _int_range(raw, "away_after", 30, 3600)
    blind = _int_range(raw, "blind_after", 15, 600)
    if not poll < blind < away:
        raise ConfigError("poll_interval < blind_after < away_after is required")
    log_level = _get(raw, "log_level", str)
    if log_level not in ("info", "debug"):
        raise ConfigError("option 'log_level' must be info or debug")
    for key in REMOVED_OPTIONS:
        if key in raw:
            log.info("option '%s' is no longer used; remove it from the add-on options", key)
    credentials = {key: _get(raw, key, str) for key in ("username", "password")}
    for key, value in credentials.items():
        if not value:
            raise ConfigError(f"option '{key}' is empty: set it to !secret srm_presence_{key}")
    mqtt_host = _get(raw, "mqtt_host", str).strip()
    if not mqtt_host:
        raise ConfigError("option 'mqtt_host' must not be empty")
    mqtt = {key: _get(raw, key, str) for key in ("mqtt_username", "mqtt_password")}
    if bool(mqtt["mqtt_username"]) != bool(mqtt["mqtt_password"]):
        empty = "mqtt_password" if mqtt["mqtt_username"] else "mqtt_username"
        raise ConfigError(
            f"option '{empty}' is empty: set it to !secret srm_presence_{empty}, "
            "or empty both to use the Supervisor's MQTT service"
        )
    return Options(
        host=host,
        port=_int_range(raw, "port", 1, 65535),
        https=_get(raw, "https", bool),
        verify_ssl=_get(raw, "verify_ssl", bool),
        username=credentials["username"],
        password=credentials["password"],
        poll_interval=poll,
        away_after=away,
        blind_after=blind,
        probe=_get(raw, "probe", bool),
        log_level=log_level,
        mqtt_host=mqtt_host,
        mqtt_port=_int_range(raw, "mqtt_port", 1, 65535),
        mqtt_username=mqtt["mqtt_username"],
        mqtt_password=mqtt["mqtt_password"],
    )


def load(path: str) -> Options:
    try:
        with open(path, encoding="utf-8") as handle:
            raw = json.load(handle)
    except (OSError, ValueError) as err:
        raise ConfigError(f"cannot read options file: {type(err).__name__}") from None
    return parse(raw)
