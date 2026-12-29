"""MQTT topics, payload builders and a thin paho publisher. Everything is retained, QoS 1."""
import json
from datetime import datetime, timezone
from typing import Any

import paho.mqtt.client as mqtt

BASE = "srm_presence"
STATUS_TOPIC = f"{BASE}/status"
SOURCE_TOPIC = f"{BASE}/source"
DIAG_TOPIC = f"{BASE}/diag"
DISCOVERY_PREFIX = "homeassistant"
BRIDGE_ID = "srm_presence_bridge"


def tracker_topic(dev_id: str, leaf: str) -> str:
    return f"{BASE}/tracker/{dev_id}/{leaf}"


def tracker_config_topic(dev_id: str) -> str:
    return f"{DISCOVERY_PREFIX}/device_tracker/srm_presence_{dev_id}/config"


def iso(epoch: float | None) -> str | None:
    if epoch is None:
        return None
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat(timespec="seconds")


def attributes_payload(dev: Any) -> str:
    """dev is a logic.Device. Never contains latitude/longitude/gps_accuracy (they would set a GPS position)."""
    attrs = dev.attrs
    return json.dumps({
        "mac": dev.mac,
        "ip": dev.last_ip,
        "hostname": attrs.get("hostname"),
        "connection": attrs.get("connection"),
        "band": attrs.get("band"),
        "mesh_node_id": attrs.get("mesh_node_id"),
        "is_wireless": attrs.get("is_wireless"),
        "last_seen": iso(dev.last_seen),
        "seen_by": dev.seen_by,
        "router_misses": dev.router_misses,
    })


def diag_payload(diag: dict[str, Any]) -> str:
    return json.dumps({**diag, "last_poll": iso(diag["last_poll"])})


def tracker_config(dev_id: str, name: str, version: str, extra: bool) -> str:
    config: dict[str, Any] = {
        "name": None,
        "unique_id": f"srm_presence_{dev_id}",
        "default_entity_id": f"device_tracker.srm_{dev_id}",
        "state_topic": tracker_topic(dev_id, "state"),
        "json_attributes_topic": tracker_topic(dev_id, "attributes"),
        "source_type": "router",
        "availability": [{"topic": STATUS_TOPIC}, {"topic": SOURCE_TOPIC}],
        "availability_mode": "all",
        "device": {
            "identifiers": [f"srm_presence_{dev_id}"],
            "name": name,
            "manufacturer": "Synology SRM",
            "model": "Router client",
            "via_device": BRIDGE_ID,
        },
        "origin": {"name": "srm-presence", "sw": version},
    }
    if extra:
        config["enabled_by_default"] = False
    return json.dumps(config)


def diag_configs(version: str) -> dict[str, str]:
    """Discovery topic -> payload for the bridge diagnostics."""
    device = {"identifiers": [BRIDGE_ID], "name": "SRM Presence", "manufacturer": "Windyo/addons"}
    origin = {"name": "srm-presence", "sw": version}

    def entity(domain: str, key: str, name: str, **extra: Any) -> tuple[str, str]:
        config = {
            "name": name,
            "unique_id": f"srm_presence_{key}",
            "default_entity_id": f"{domain}.srm_presence_{key}",
            "entity_category": "diagnostic",
            "availability_topic": STATUS_TOPIC,
            "state_topic": DIAG_TOPIC,
            "device": device,
            "origin": origin,
            **extra,
        }
        return f"{DISCOVERY_PREFIX}/{domain}/srm_presence_{key}/config", json.dumps(config)

    entities = [
        entity("binary_sensor", "router", "Router", device_class="connectivity",
               state_topic=SOURCE_TOPIC, payload_on="online", payload_off="offline"),
        entity("sensor", "last_poll", "Last poll", device_class="timestamp",
               value_template="{{ value_json.last_poll if value_json.last_poll else None }}"),
        entity("sensor", "status", "Status", value_template="{{ value_json.status }}"),
        entity("sensor", "online_clients", "Online clients", state_class="measurement",
               value_template="{{ value_json.online_clients }}"),
        entity("sensor", "router_misses", "Router misses", state_class="total_increasing",
               value_template="{{ value_json.router_misses }}"),
    ]
    return dict(entities)


class Publisher:
    """paho 2.x client with LWT. `generation` increases on every (re)connect so the caller can republish."""

    def __init__(self, host: str, port: int, username: str | None, password: str | None, tls: bool):
        self.generation = 0
        self._client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="srm_presence")
        if username:
            self._client.username_pw_set(username, password)
        if tls:
            self._client.tls_set()
        self._client.will_set(STATUS_TOPIC, "offline", qos=1, retain=True)
        self._client.on_connect = self._on_connect
        self._client.reconnect_delay_set(min_delay=1, max_delay=60)
        self._host, self._port = host, port

    def _on_connect(self, client: mqtt.Client, _userdata: Any, _flags: Any, reason_code: Any, _props: Any) -> None:
        if reason_code.is_failure:
            return
        client.publish(STATUS_TOPIC, "online", qos=1, retain=True)
        self.generation += 1

    def start(self) -> None:
        self._client.connect_async(self._host, self._port, keepalive=60)
        self._client.loop_start()

    def publish(self, topic: str, payload: str) -> None:
        self._client.publish(topic, payload, qos=1, retain=True)

    def close(self) -> None:
        """Publish offline (clean shutdown does not trigger the LWT), flush, disconnect."""
        info = self._client.publish(STATUS_TOPIC, "offline", qos=1, retain=True)
        try:
            info.wait_for_publish(timeout=5)
        except (RuntimeError, ValueError):
            pass
        self._client.disconnect()
        self._client.loop_stop()
