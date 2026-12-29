import json
from types import SimpleNamespace
from unittest import mock

from srm_presence import mqtt_out
from srm_presence.logic import Tracker


def tracker(**kw):
    base = dict(key="020000000008", object_id="srm_phone", mac="02:00:00:00:00:08", router_name="Phone",
                state="home", last_seen=1767000000.0, last_ip="192.0.2.56", seen_by="router", router_misses=2,
                attrs={"hostname": "Phone", "band": "5G", "is_wireless": True})
    return Tracker(**{**base, **kw})


def test_attributes_payload():
    trk = tracker(mac_history=[{"mac": "02:00:00:00:00:07", "until": "2025-12-01T00:00:00+00:00"}])
    data = json.loads(mqtt_out.attributes_payload(trk))
    assert data == {
        "mac": "02:00:00:00:00:08", "ip": "192.0.2.56", "hostname": "Phone", "router_name": "Phone",
        "mac_history": ["02:00:00:00:00:07"], "connection": None, "band": "5G",
        "mesh_node_id": None, "is_wireless": True,
        "last_seen": "2025-12-29T09:20:00+00:00", "seen_by": "router", "router_misses": 2,
    }
    assert not {"latitude", "longitude", "gps_accuracy"} & data.keys()


def test_attributes_with_nothing_known():
    data = json.loads(mqtt_out.attributes_payload(tracker(last_seen=None, seen_by=None, attrs={}, router_name=None)))
    assert data["last_seen"] is None and data["router_name"] is None and data["mac_history"] == []


def test_tracker_config():
    cfg = json.loads(mqtt_out.tracker_config(tracker(), "1.0.0"))
    assert cfg["name"] is None and cfg["unique_id"] == "srm_presence_020000000008"
    assert cfg["default_entity_id"] == "device_tracker.srm_phone"
    assert cfg["state_topic"] == "srm_presence/tracker/020000000008/state"
    assert cfg["json_attributes_topic"] == "srm_presence/tracker/020000000008/attributes"
    assert cfg["source_type"] == "router" and cfg["availability_mode"] == "all"
    assert cfg["availability"] == [{"topic": "srm_presence/status"}, {"topic": "srm_presence/source"}]
    assert cfg["device"] == {"identifiers": ["srm_presence_020000000008"], "name": "Phone",
                             "manufacturer": "Synology SRM", "model": "Router client", "via_device": "srm_presence_bridge"}
    assert cfg["origin"] == {"name": "srm-presence", "sw": "1.0.0"}
    assert cfg["enabled_by_default"] is False
    assert mqtt_out.tracker_config_topic("020000000008") == "homeassistant/device_tracker/srm_presence_020000000008/config"


def test_migrated_tracker_is_not_disabled_by_default():
    cfg = json.loads(mqtt_out.tracker_config(tracker(key="phone", migrated=True), "1.0.0"))
    assert "enabled_by_default" not in cfg and cfg["unique_id"] == "srm_presence_phone"


def test_device_name_falls_back_to_mac():
    cfg = json.loads(mqtt_out.tracker_config(tracker(router_name=None), "1.0.0"))
    assert cfg["device"]["name"] == "02:00:00:00:00:08"


def test_event_config():
    topic, payload = mqtt_out.event_config("1.0.0")
    cfg = json.loads(payload)
    assert topic == "homeassistant/event/srm_presence_identity/config"
    assert cfg["unique_id"] == "srm_presence_identity" and cfg["default_entity_id"] == "event.srm_presence_identity"
    assert cfg["name"] == "Identity" and cfg["event_types"] == ["identity_followed", "possible_same_device"]
    assert cfg["state_topic"] == "srm_presence/identity" and cfg["availability_topic"] == "srm_presence/status"
    assert cfg["device"]["identifiers"] == ["srm_presence_bridge"]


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
        pub.publish("e", "v", retain=False)
        client.publish.assert_called_with("e", "v", qos=1, retain=False)
        assert pub.generation == 0
        pub._on_connect(client, None, None, SimpleNamespace(is_failure=False), None)
        client.publish.assert_called_with("srm_presence/status", "online", qos=1, retain=True)
        assert pub.generation == 1
        pub._on_connect(client, None, None, SimpleNamespace(is_failure=True), None)
        assert pub.generation == 1
        assert client.on_connect_fail == pub._on_connect_fail
        pub.close()
        client.publish.assert_called_with("srm_presence/status", "offline", qos=1, retain=True)
        client.disconnect.assert_called_once()
        client.loop_stop.assert_called_once()


class _Refused:
    is_failure = True

    def __str__(self):
        return "Not authorized"


def test_publisher_logs_refused_and_failed_connections(caplog):
    caplog.set_level("INFO", logger="srm_presence")
    with mock.patch.object(mqtt_out.mqtt, "Client") as client_cls:
        pub = mqtt_out.Publisher("broker", 1883, "u", "p", False)
        pub._on_connect(client_cls.return_value, None, None, _Refused(), None)
        pub._on_connect_fail(client_cls.return_value, None)
        pub._on_connect(client_cls.return_value, None, None, SimpleNamespace(is_failure=False), None)
    assert [r.getMessage() for r in caplog.records] == [
        "MQTT broker refused the connection: Not authorized",
        "MQTT broker broker:1883 unreachable, retrying",
        "MQTT connected",
    ]
