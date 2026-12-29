"""Add-on options: loading and validation (the Supervisor validates too; this is the second line)."""
import json
import re
from dataclasses import dataclass
from typing import Any

ID_RE = re.compile(r"^[a-z0-9_]{1,40}$")
MAC_RE = re.compile(r"^[0-9a-fA-F]{2}(:[0-9a-fA-F]{2}){5}$")


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class DeviceOption:
    id: str
    name: str
    mac: str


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
    devices: tuple[DeviceOption, ...] = ()
    expose_all_clients: bool = False
    log_level: str = "info"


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


def _parse_devices(raw_devices: Any) -> tuple[DeviceOption, ...]:
    if not isinstance(raw_devices, list):
        raise ConfigError("option 'devices' must be a list")
    devices: list[DeviceOption] = []
    for index, item in enumerate(raw_devices):
        if not isinstance(item, dict):
            raise ConfigError(f"devices[{index}] must be a mapping")
        dev_id = _get(item, "id", str)
        name = _get(item, "name", str)
        mac = _get(item, "mac", str)
        if not ID_RE.match(dev_id):
            raise ConfigError(f"devices[{index}].id must match {ID_RE.pattern}")
        if not MAC_RE.match(mac):
            raise ConfigError(f"devices[{index}].mac must look like XX:XX:XX:XX:XX:XX")
        devices.append(DeviceOption(dev_id, name, mac.lower()))
    for label, values in (("id", [d.id for d in devices]), ("mac", [d.mac for d in devices])):
        if len(set(values)) != len(values):
            raise ConfigError(f"device {label} values must be unique")
    return tuple(devices)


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
    credentials = {key: _get(raw, key, str) for key in ("username", "password")}
    for key, value in credentials.items():
        if not value:
            raise ConfigError(f"option '{key}' is empty: set it to !secret srm_presence_{key}")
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
        devices=_parse_devices(raw.get("devices", [])),
        expose_all_clients=_get(raw, "expose_all_clients", bool),
        log_level=log_level,
    )


def load(path: str) -> Options:
    try:
        with open(path, encoding="utf-8") as handle:
            raw = json.load(handle)
    except (OSError, ValueError) as err:
        raise ConfigError(f"cannot read options file: {type(err).__name__}") from None
    return parse(raw)
