import json
from types import SimpleNamespace
from unittest import mock

from srm_presence import mqtt_out
from srm_presence.logic import Device


def device(**kw):
    base = dict(id="s22", name="S22", mac="02:00:00:00:00:08", state="home", last_seen=1767000000.0,
                last_ip="192.0.2.56", seen_by="router", router_misses=2,
                attrs={"hostname": "s22", "band": "5G", "is_wireless": True})
    return Device(**{**base, **kw})


def test_attributes_payload():
    data = json.loads(mqtt_out.attributes_payload(device()))
    assert data == {
        "mac": "02:00:00:00:00:08", "ip": "192.0.2.56", "hostname": "s22", "connection": None, "band": "5G",
        "mesh_node_id": None, "is_wireless": True,
        "last_seen": "2025-12-29T09:20:00+00:00", "seen_by": "router", "router_misses": 2,
    }
    assert not {"latitude", "longitude", "gps_accuracy"} & data.keys()


def test_attributes_with_nothing_known():
    data = json.loads(mqtt_out.attributes_payload(device(last_seen=None, seen_by=None, attrs={})))
    assert data["last_seen"] is None


def test_tracker_config():
    cfg = json.loads(mqtt_out.tracker_config("s22", "S22", "1.0.0", False))
    assert cfg["name"] is None and cfg["unique_id"] == "srm_presence_s22"
    assert cfg["default_entity_id"] == "device_tracker.srm_s22"
    assert cfg["state_topic"] == "srm_presence/tracker/s22/state"
    assert cfg["json_attributes_topic"] == "srm_presence/tracker/s22/attributes"
    assert cfg["source_type"] == "router" and cfg["availability_mode"] == "all"
    assert cfg["availability"] == [{"topic": "srm_presence/status"}, {"topic": "srm_presence/source"}]
    assert cfg["device"]["via_device"] == "srm_presence_bridge"
    assert cfg["origin"] == {"name": "srm-presence", "sw": "1.0.0"}
    assert "enabled_by_default" not in cfg
    assert json.loads(mqtt_out.tracker_config("mac_a", "x", "d", True))["enabled_by_default"] is False
    assert mqtt_out.tracker_config_topic("s22") == "homeassistant/device_tracker/srm_presence_s22/config"


def test_diag_configs():
    configs = {t: json.loads(p) for t, p in mqtt_out.diag_configs("dev").items()}
    assert sorted(t.split("/")[-2] for t in configs) == [
        "srm_presence_last_poll", "srm_presence_online_clients", "srm_presence_router",
        "srm_presence_router_misses", "srm_presence_status"]
    router = configs["homeassistant/binary_sensor/srm_presence_router/config"]
    assert router["state_topic"] == "srm_presence/source"
    assert (router["payload_on"], router["payload_off"], router["device_class"]) == ("online", "offline", "connectivity")
    last = configs["homeassistant/sensor/srm_presence_last_poll/config"]
    assert last["device_class"] == "timestamp" and last["state_topic"] == "srm_presence/diag"
    assert "else None" in last["value_template"]
    for cfg in configs.values():
        assert cfg["entity_category"] == "diagnostic"
        assert cfg["availability_topic"] == "srm_presence/status"
        assert cfg["device"]["identifiers"] == ["srm_presence_bridge"]
    misses = configs["homeassistant/sensor/srm_presence_router_misses/config"]
    assert misses["state_class"] == "total_increasing"


def test_diag_payload():
    data = json.loads(mqtt_out.diag_payload({
        "status": "ok", "last_poll": None, "online_clients": 3, "router_misses": 1, "error": None, "probe": "ok"}))
    assert data["last_poll"] is None and data["online_clients"] == 3


def test_publisher_lwt_online_and_clean_close():
    with mock.patch.object(mqtt_out.mqtt, "Client") as client_cls:
        client = client_cls.return_value
        pub = mqtt_out.Publisher("broker", 1883, "u", "p", False)
        client.will_set.assert_called_once_with("srm_presence/status", "offline", qos=1, retain=True)
        client.username_pw_set.assert_called_once_with("u", "p")
        pub.start()
        client.connect_async.assert_called_once()
        client.loop_start.assert_called_once()
        pub.publish("t", "v")
        client.publish.assert_called_with("t", "v", qos=1, retain=True)
        assert pub.generation == 0
        pub._on_connect(client, None, None, SimpleNamespace(is_failure=False), None)
        client.publish.assert_called_with("srm_presence/status", "online", qos=1, retain=True)
        assert pub.generation == 1
        pub._on_connect(client, None, None, SimpleNamespace(is_failure=True), None)
        assert pub.generation == 1
        pub.close()
        client.publish.assert_called_with("srm_presence/status", "offline", qos=1, retain=True)
        client.disconnect.assert_called_once()
        client.loop_stop.assert_called_once()
