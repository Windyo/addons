import json
from srm_stub import FakeSrm, ok

from srm_presence import mqtt_out
from srm_presence.config import parse
from srm_presence.logic import Presence
from srm_presence.service import Service, load_state
from srm_presence.srm import SrmClient

MAC = "02:00:00:00:00:08"
KEY = "020000000008"
T0 = 1_000_000.0
STATE = f"srm_presence/tracker/{KEY}/state"
SOURCE = "srm_presence/source"


class FakePublisher:
    def __init__(self):
        self.sent = []
        self.retained = {}  # (topic, payload) index of the retain flag of every publish
        self.generation = 1
        self.closed = False

    def publish(self, topic, payload, retain=True):
        self.sent.append((topic, payload))
        self.retained.setdefault((topic, payload), []).append(retain)

    def close(self):
        self.closed = True
        self.sent.append((mqtt_out.STATUS_TOPIC, "offline"))

    def values(self, topic):
        return [p for t, p in self.sent if t == topic]


class Clock:
    now = T0

    def __call__(self):
        return self.now


def options(probe=True, mqtt_username="", mqtt_password=""):
    return parse({
        "host": "x", "port": 1, "https": False, "verify_ssl": False, "username": "u", "password": "p",
        "poll_interval": 15, "away_after": 300, "blind_after": 60, "probe": probe, "log_level": "info",
        "mqtt_host": "broker", "mqtt_port": 1884, "mqtt_username": mqtt_username, "mqtt_password": mqtt_password,
    })


def phone(mode, mac=MAC, name="Phone", ip="192.0.2.56"):
    return {"mac": mac.upper(), "is_online": mode == "online", "ip_addr": ip, "hostname": name, "band": "5G"}


def run_clients(tmp_path, clients_at, duration, probe_result="not_seen", probe=True, presence=None):
    """clients_at(elapsed) -> list of router records, or None when the router gives garbage."""
    clock, pub, probes = Clock(), FakePublisher(), []
    opts = options(probe)
    with FakeSrm() as srv:
        def devices():
            clients = clients_at(clock.now - T0)
            return b"<html>hang</html>" if clients is None else ok({"devices": clients})

        srv.devices = devices
        srm = SrmClient("127.0.0.1", srv.port, False, False, "u", "p", 2.0, clock)
        presence = presence or Presence(opts.away_after, opts.blind_after, opts.probe)
        state_path = str(tmp_path / "state.json")

        def probe_fn(ip, mac):
            probes.append((ip, mac))
            return probe_result

        def wait(seconds):
            clock.now += seconds
            return clock.now - T0 >= duration

        Service(opts, srm, presence, pub, "dev", state_path, clock, probe_fn).run(wait)
    return pub, probes, presence, state_path


def run_scenario(tmp_path, mode_at, duration, probe_result="not_seen", probe=True):
    """mode_at(elapsed) -> "online" | "offline" (listed, not online) | "down" (router gives garbage)."""
    def clients_at(t):
        mode = mode_at(t)
        return None if mode == "down" else [phone(mode)]

    return run_clients(tmp_path, clients_at, duration, probe_result, probe)


def test_arrival_publishes_discovery_state_and_source(tmp_path):
    pub, _, _, state_path = run_scenario(tmp_path, lambda t: "online", 20)
    topics = [t for t, _ in pub.sent]
    assert topics.index(f"homeassistant/device_tracker/srm_presence_{KEY}/config") < topics.index(STATE)
    assert pub.values(STATE) == ["home"]  # published once, not on every poll
    assert pub.values(SOURCE) == ["online"]
    assert len(pub.values(mqtt_out.DIAG_TOPIC)) >= 2
    attrs = json.loads(pub.values(f"srm_presence/tracker/{KEY}/attributes")[-1])
    assert attrs["band"] == "5G" and attrs["seen_by"] == "router"
    assert pub.sent[-1] == (mqtt_out.STATUS_TOPIC, "offline") and pub.closed
    assert json.load(open(state_path))["trackers"][KEY]["state"] == "home"


def test_blindness_goes_unavailable_never_not_home_then_recovers(tmp_path):
    def mode(t):
        return "down" if 60 <= t < 600 else "online"

    pub, probes, _, _ = run_scenario(tmp_path, mode, 700)
    assert pub.values(SOURCE) == ["online", "offline", "online"]
    assert pub.values(STATE) == ["home"]
    assert probes == []
    statuses = [json.loads(p)["status"] for p in pub.values(mqtt_out.DIAG_TOPIC)]
    assert "http" in statuses and statuses[-1] == "ok"


def test_blind_while_device_leaves_then_recheck_instead_of_not_home(tmp_path):
    def mode(t):
        if t < 30:
            return "online"
        return "down" if t < 500 else "offline"

    pub, probes, _, _ = run_scenario(tmp_path, mode, 560)
    states = pub.values(STATE)
    assert states == ["home", "not_home"]
    assert len(probes) == 1  # decided only after recovery, via recheck
    topics = [(t, p) for t, p in pub.sent if t in (STATE, SOURCE)]
    assert topics.index((SOURCE, "online")) == 0
    assert topics.index((STATE, "not_home")) > topics.index((SOURCE, "offline")) + 1


def test_departure_after_away_after_with_negative_recheck(tmp_path):
    pub, probes, _, _ = run_scenario(tmp_path, lambda t: "online" if t < 45 else "offline", 420)
    assert pub.values(STATE) == ["home", "not_home"]
    assert probes == [("192.0.2.56", MAC)]
    assert json.loads(pub.values(f"srm_presence/tracker/{KEY}/attributes")[-1])["last_seen"] is not None
    assert pub.values(SOURCE) == ["online"]


def test_positive_probe_keeps_home(tmp_path):
    pub, probes, presence, _ = run_scenario(
        tmp_path, lambda t: "online" if t < 45 else "offline", 420, probe_result="seen")
    assert "not_home" not in pub.values(STATE)
    assert presence.trackers[KEY].seen_by == "probe" and presence.router_misses >= 1
    last = json.loads(pub.values(mqtt_out.DIAG_TOPIC)[-1])
    assert last["router_misses"] >= 1 and last["status"] == "ok"


def test_probe_off_never_probes(tmp_path):
    pub, probes, _, _ = run_scenario(tmp_path, lambda t: "online" if t < 45 else "offline", 420, probe=False)
    assert probes == [] and pub.values(STATE) == ["home", "not_home"]
    assert json.loads(pub.values(mqtt_out.DIAG_TOPIC)[-1])["probe"] == "off"


def test_probe_unavailable_is_reported(tmp_path):
    pub, _, _, _ = run_scenario(
        tmp_path, lambda t: "online" if t < 45 else "offline", 420, probe_result="unavailable")
    last = json.loads(pub.values(mqtt_out.DIAG_TOPIC)[-1])
    assert last["status"] == "probe_unavailable" and last["probe"] == "unavailable"


def test_restart_restores_state_and_republishes_everything(tmp_path):
    _, _, presence, state_path = run_scenario(tmp_path, lambda t: "online", 20)
    fresh = Presence(300, 60, True)
    fresh.restore(load_state(state_path))
    assert fresh.trackers[KEY].state == "home"
    pub = FakePublisher()
    Service(options(), None, fresh, pub, "dev", state_path, Clock())._publish_all()
    assert any(t == f"homeassistant/device_tracker/srm_presence_{KEY}/config" for t, _ in pub.sent)
    assert (STATE, "home") in pub.sent
    assert any(t == "homeassistant/event/srm_presence_identity/config" for t, _ in pub.sent)
    assert (mqtt_out.SOURCE_TOPIC, "online") not in pub.sent  # unknown until the first poll


def test_load_state_tolerates_garbage(tmp_path):
    path = tmp_path / "s.json"
    assert load_state(str(path)) == {}
    path.write_text("{oops")
    assert load_state(str(path)) == {}
    path.write_text("[1]")
    assert load_state(str(path)) == {}


def test_v1_state_is_migrated_and_keeps_entity_ids(tmp_path):
    path = tmp_path / "state.json"
    path.write_text(json.dumps({"router_misses": 0, "devices": {"phone": {
        "name": "Phone", "mac": MAC, "extra": False, "state": "home", "last_seen": T0 - 5, "last_ip": "192.0.2.56",
        "seen_by": "router", "router_misses": 0, "attrs": {}}}}))
    presence = Presence(300, 60, True)
    presence.restore(load_state(str(path)))
    pub, _, _, state_path = run_clients(tmp_path, lambda t: [phone("online", name="Galaxy-S21")], 20, presence=presence)
    cfg = json.loads(pub.values("homeassistant/device_tracker/srm_presence_phone/config")[0])
    assert cfg["unique_id"] == "srm_presence_phone" and cfg["default_entity_id"] == "device_tracker.srm_phone"
    assert "enabled_by_default" not in cfg
    renamed = json.loads(pub.values("homeassistant/device_tracker/srm_presence_phone/config")[-1])
    assert renamed["device"]["name"] == "Galaxy-S21" and renamed["unique_id"] == "srm_presence_phone"
    assert set(pub.values("srm_presence/tracker/phone/state")) == {"home"}
    assert list(json.load(open(state_path))["trackers"]) == ["phone"]


def test_new_client_discovery_disabled_by_default_and_rename_republishes(tmp_path):
    def clients(t):
        return [phone("online", name="Phone" if t < 60 else "My Phone")]

    pub, _, _, _ = run_clients(tmp_path, clients, 120)
    topic = f"homeassistant/device_tracker/srm_presence_{KEY}/config"
    configs = [json.loads(p) for p in pub.values(topic)]
    assert len(configs) == 2
    assert configs[0]["enabled_by_default"] is False and configs[0]["device"]["name"] == "Phone"
    assert configs[1]["device"]["name"] == "My Phone"
    assert {c["default_entity_id"] for c in configs} == {"device_tracker.srm_phone"}
    assert json.loads(pub.values(f"srm_presence/tracker/{KEY}/attributes")[-1])["router_name"] == "My Phone"


def test_history_only_clients_get_no_discovery(tmp_path):
    pub, _, _, _ = run_clients(tmp_path, lambda t: [phone("offline"), phone("online", "00:11:22:33:44:55", "PC")], 20)
    topics = [t for t, _ in pub.sent if t.startswith("homeassistant/device_tracker/")]
    assert topics == ["homeassistant/device_tracker/srm_presence_001122334455/config"]


def test_follow_publishes_non_retained_event_and_no_away(tmp_path):
    new = "02:00:00:00:00:09"

    def clients(t):
        if t < 40:
            return [phone("online")]
        return [phone("offline"), phone("online", new, ip="192.0.2.99")]

    pub, probes, presence, _ = run_clients(tmp_path, clients, 420)
    assert "not_home" not in pub.values(STATE) and probes == []
    events = [p for p in pub.values(mqtt_out.EVENT_TOPIC)]
    assert len(events) == 1
    assert json.loads(events[0]) == {"event_type": "identity_followed", "name": "Phone", "old_mac": MAC,
                                     "new_mac": new, "tracker": "device_tracker.srm_phone", "reason": None}
    assert pub.retained[(mqtt_out.EVENT_TOPIC, events[0])] == [False]
    assert pub.retained[(f"homeassistant/device_tracker/srm_presence_{KEY}/config",
                         pub.values(f"homeassistant/device_tracker/srm_presence_{KEY}/config")[0])] == [True]
    attrs = json.loads(pub.values(f"srm_presence/tracker/{KEY}/attributes")[-1])
    assert attrs["mac"] == new and attrs["mac_history"] == [MAC] and attrs["ip"] == "192.0.2.99"
    assert presence.trackers[KEY].mac == new


def test_possible_same_device_event_is_not_retained(tmp_path):
    new = "02:00:00:00:00:09"
    pub, _, presence, _ = run_clients(
        tmp_path, lambda t: [phone("online"), phone("online", new, ip="192.0.2.99")] if t >= 15 else [phone("online")],
        400)
    events = pub.values(mqtt_out.EVENT_TOPIC)
    assert [json.loads(e)["reason"] for e in events] == ["old_mac_online"]
    assert pub.retained[(mqtt_out.EVENT_TOPIC, events[0])] == [False]
    assert len(presence.trackers) == 2
    assert pub.values("srm_presence/tracker/020000000009/state") == ["home"]


def test_probe_budget_defers_the_rest_and_keeps_them_home(tmp_path):
    macs = [f"02:00:00:00:01:{i:02x}" for i in range(20)]

    def clients(t):
        mode = "online" if t < 30 else "offline"
        return [phone(mode, m, f"Dev{i}", f"192.0.2.{100 + i}") for i, m in enumerate(macs)]

    # last online poll at 15 s: all 20 turn due at the 315 s poll: 16 probed, 4 deferred
    pub, probes, presence, _ = run_clients(tmp_path, clients, 316)
    assert len(probes) == 16 + 0 and len({ip for ip, _ in probes}) == 16
    states = [t.state for t in presence.trackers.values()]
    assert states.count("not_home") == 16 and states.count("home") == 4
    deferred = [k for k, t in presence.trackers.items() if t.state == "home"]
    assert [presence.trackers[k].mac for k in deferred] == macs[16:]
    # next poll decides the four (probed now)
    pub, probes, presence, _ = run_clients(tmp_path, clients, 331)
    assert len(probes) == 20
    assert {t.state for t in presence.trackers.values()} == {"not_home"}


def test_probes_run_concurrently_but_never_more_than_eight(tmp_path):
    import threading
    import time

    macs = [f"02:00:00:00:01:{i:02x}" for i in range(12)]
    active, peak, lock = [0], [0], threading.Lock()

    def slow_probe(ip, mac):
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        time.sleep(0.05)
        with lock:
            active[0] -= 1
        return "not_seen"

    clock, pub = Clock(), FakePublisher()
    presence = Presence(300, 60, True)
    clients = [phone("online", m, f"Dev{i}", f"192.0.2.{100 + i}") for i, m in enumerate(macs)]
    presence.on_poll_ok(clients, T0)
    with FakeSrm() as srv:
        srv.devices = lambda: ok({"devices": [phone("offline", m, f"Dev{i}") for i, m in enumerate(macs)]})
        srm = SrmClient("127.0.0.1", srv.port, False, False, "u", "p", 2.0, clock)
        svc = Service(options(), srm, presence, pub, "dev", str(tmp_path / "s.json"), clock, slow_probe)
        clock.now = T0 + 400
        svc.run_once()
        svc._pool.shutdown()
    assert 2 <= peak[0] <= 8
    assert {t.state for t in presence.trackers.values()} == {"not_home"}


def _diag_count(pub):
    return len(pub.values(mqtt_out.DIAG_TOPIC))


def test_diag_is_quiet_between_changes(tmp_path):
    pub, _, _, _ = run_scenario(tmp_path, lambda t: "online", 280)
    assert _diag_count(pub) == 2  # initial + first poll (last_poll appears), then nothing for 280 s
    assert json.loads(pub.values(mqtt_out.DIAG_TOPIC)[-1])["last_poll"] is not None


def test_diag_heartbeat_refreshes_after_300_seconds(tmp_path):
    quiet, _, _, _ = run_scenario(tmp_path, lambda t: "online", 280)
    beat, _, _, _ = run_scenario(tmp_path, lambda t: "online", 330)
    assert _diag_count(beat) == _diag_count(quiet) + 1
    first, last = (json.loads(p)["last_poll"] for p in (beat.values(mqtt_out.DIAG_TOPIC)[1], beat.values(mqtt_out.DIAG_TOPIC)[-1]))
    assert last > first


def _supervisor(status, body):
    import http.server
    import threading

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_port}"


def test_fetch_mqtt_error_names_status_and_supervisor_message():
    import pytest
    from srm_presence.service import fetch_mqtt

    server, url = _supervisor(400, {"result": "error", "message": "Service not enabled"})
    try:
        with pytest.raises(ValueError, match="HTTP 400: Service not enabled"):
            fetch_mqtt(url, "token")
    finally:
        server.shutdown()


def test_fetch_mqtt_returns_data_on_ok():
    from srm_presence.service import fetch_mqtt

    server, url = _supervisor(200, {"result": "ok", "data": {"host": "core-mosquitto", "port": 1883}})
    try:
        assert fetch_mqtt(url, "token") == {"host": "core-mosquitto", "port": 1883}
    finally:
        server.shutdown()


def test_mqtt_settings_use_the_options_login_without_asking_the_supervisor(monkeypatch):
    import threading
    from srm_presence import service

    monkeypatch.setattr(service, "fetch_mqtt", lambda *a: (_ for _ in ()).throw(AssertionError("asked the Supervisor")))
    creds = service.mqtt_settings(options(mqtt_username="mu", mqtt_password="mp"), threading.Event())
    assert creds == {"host": "broker", "port": 1884, "username": "mu", "password": "mp", "ssl": False}


def test_mqtt_settings_without_login_retry_the_supervisor_and_stop(monkeypatch, caplog):
    import threading
    from srm_presence import service

    server, url = _supervisor(400, {"result": "error", "message": "Service not enabled"})
    monkeypatch.setenv("SRM_PRESENCE_SUPERVISOR_URL", url)
    monkeypatch.setenv("SUPERVISOR_TOKEN", "token")
    stop = threading.Event()
    stop.set()  # the first wait returns at once
    try:
        assert service.mqtt_settings(options(), stop) is None
    finally:
        server.shutdown()
    assert "MQTT service not available (ValueError: HTTP 400: Service not enabled), retrying in 30 s" in caplog.text
