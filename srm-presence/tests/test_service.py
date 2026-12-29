import json
from dataclasses import replace

from srm_stub import FakeSrm, ok

from srm_presence import mqtt_out
from srm_presence.config import parse
from srm_presence.logic import Presence
from srm_presence.service import Service, load_state
from srm_presence.srm import SrmClient

MAC = "02:00:00:00:00:08"
T0 = 1_000_000.0
STATE = "srm_presence/tracker/s22/state"
SOURCE = "srm_presence/source"


class FakePublisher:
    def __init__(self):
        self.sent = []
        self.generation = 1
        self.closed = False

    def publish(self, topic, payload):
        self.sent.append((topic, payload))

    def close(self):
        self.closed = True
        self.sent.append((mqtt_out.STATUS_TOPIC, "offline"))

    def values(self, topic):
        return [p for t, p in self.sent if t == topic]


class Clock:
    now = T0

    def __call__(self):
        return self.now


def options(probe=True):
    return parse({
        "host": "x", "port": 1, "https": False, "verify_ssl": False, "username": "u", "password": "p",
        "poll_interval": 15, "away_after": 300, "blind_after": 60, "probe": probe,
        "devices": [{"id": "s22", "name": "S22", "mac": MAC}],
        "expose_all_clients": False, "log_level": "info",
    })


def run_scenario(tmp_path, mode_at, duration, probe_result="not_seen", probe=True, expose_all=False, extra_rec=None):
    """mode_at(elapsed) -> "online" | "offline" (listed, not online) | "down" (router gives garbage)."""
    clock, pub, probes = Clock(), FakePublisher(), []
    opts = options(probe)
    opts = replace(opts, expose_all_clients=expose_all)
    with FakeSrm() as srv:
        def devices():
            mode = mode_at(clock.now - T0)
            if mode == "down":
                return b"<html>hang</html>"
            return ok({"devices": [{"mac": MAC.upper(), "is_online": mode == "online", "ip_addr": "192.0.2.56",
                                    "hostname": "s22", "band": "5G"}] + (extra_rec or [])})

        srv.devices = devices
        srm = SrmClient("127.0.0.1", srv.port, False, False, "u", "p", 2.0, clock)
        presence = Presence([("s22", "S22", MAC)], opts.away_after, opts.blind_after, opts.probe, expose_all)
        state_path = str(tmp_path / "state.json")

        def probe_fn(ip, mac):
            probes.append((ip, mac))
            return probe_result

        def wait(seconds):
            clock.now += seconds
            return clock.now - T0 >= duration

        Service(opts, srm, presence, pub, "dev", state_path, [], clock, probe_fn).run(wait)
    return pub, probes, presence, state_path


def test_arrival_publishes_discovery_state_and_source(tmp_path):
    pub, _, _, state_path = run_scenario(tmp_path, lambda t: "online", 20)
    topics = [t for t, _ in pub.sent]
    assert topics.index("homeassistant/device_tracker/srm_presence_s22/config") < topics.index(STATE)
    assert pub.values(STATE) == ["home"]  # published once, not on every poll
    assert pub.values(SOURCE) == ["online"]
    assert len(pub.values(mqtt_out.DIAG_TOPIC)) >= 2
    attrs = json.loads(pub.values("srm_presence/tracker/s22/attributes")[-1])
    assert attrs["band"] == "5G" and attrs["seen_by"] == "router"
    assert pub.sent[-1] == (mqtt_out.STATUS_TOPIC, "offline") and pub.closed
    assert json.load(open(state_path))["devices"]["s22"]["state"] == "home"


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
    assert json.loads(pub.values("srm_presence/tracker/s22/attributes")[-1])["last_seen"] is not None
    assert pub.values(SOURCE) == ["online"]


def test_positive_probe_keeps_home(tmp_path):
    pub, probes, presence, _ = run_scenario(
        tmp_path, lambda t: "online" if t < 45 else "offline", 420, probe_result="seen")
    assert "not_home" not in pub.values(STATE)
    assert presence.devices["s22"].seen_by == "probe" and presence.router_misses >= 1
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


def test_restart_restores_state_and_removes_stale_devices(tmp_path):
    _, _, presence, state_path = run_scenario(tmp_path, lambda t: "online", 20)
    saved = load_state(state_path)
    saved["devices"]["old"] = {"name": "Old", "mac": "aa:aa:aa:aa:aa:aa", "extra": False, "state": "home"}
    fresh = Presence([("s22", "S22", MAC)], 300, 60, True, False)
    removed = fresh.restore(saved)
    assert removed == ["old"] and fresh.devices["s22"].state == "home"
    pub = FakePublisher()
    Service(options(), None, fresh, pub, "dev", state_path, removed, Clock())._publish_all()
    assert ("homeassistant/device_tracker/srm_presence_old/config", "") in pub.sent
    assert (STATE, "home") in pub.sent
    assert (mqtt_out.SOURCE_TOPIC, "online") not in pub.sent  # unknown until the first poll


def test_load_state_tolerates_garbage(tmp_path):
    path = tmp_path / "s.json"
    assert load_state(str(path)) == {}
    path.write_text("{oops")
    assert load_state(str(path)) == {}


def test_extras_are_never_probed(tmp_path):
    extra = [{"mac": "a8:5e:45:00:00:01", "is_online": True, "ip_addr": "192.0.2.77", "hostname": "tv"}]

    def mode(t):
        return "online" if t < 45 else "offline"

    pub, probes, _, _ = run_scenario(tmp_path, mode, 420, expose_all=True, extra_rec=extra)
    assert probes == [("192.0.2.56", MAC)]  # the extra stays online in the stub; only s22 is probed
    gone = [{**extra[0], "is_online": False}]

    def late(t):
        return "offline"

    pub, probes, _, _ = run_scenario(tmp_path, late, 700, expose_all=True, extra_rec=gone)
    assert all(ip != "192.0.2.77" for ip, _ in probes)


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
