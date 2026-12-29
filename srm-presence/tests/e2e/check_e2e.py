#!/usr/bin/env python3
"""End-to-end scenario for the srm-presence add-on, run against fake_srm.py and mosquitto.

Phases: migration from a 0.1.0 state file (the workflow pre-seeds /data/state.json and a leftover options
`devices`), discovery of every online client, follow by announced name, duplicate names, pending window.
Assumes the add-on runs with poll 5 s, away_after 30 s, blind_after 15 s.

Usage: check_e2e.py [--broker mosquitto] [--fake http://fake:8099]
       check_e2e.py --final   (only checks that srm_presence/status is a retained "offline")
"""
import argparse
import json
import sys
import threading
import time
import urllib.request

import paho.mqtt.client as mqtt

POLL, AWAY_AFTER, BLIND_AFTER = 5, 30, 15
PORT = 1883  # --port
EVENT_TOPIC = "srm_presence/identity"
FAILED = []


class Bus:
    def __init__(self, broker):
        self.lock = threading.Lock()
        self.last = {}   # topic -> latest payload (str)
        self.log = []    # (monotonic, topic, payload)
        try:
            self.c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="e2e-check")
        except AttributeError:  # paho 1.x
            self.c = mqtt.Client(client_id="e2e-check")
        self.c.on_connect = lambda c, *a: (c.subscribe("srm_presence/#"), c.subscribe("homeassistant/#"))
        self.c.on_message = self.on_message
        self.c.connect(broker, PORT, 30)
        self.c.loop_start()

    def on_message(self, _c, _u, msg):
        payload = msg.payload.decode("utf-8", "replace")
        with self.lock:
            self.last[msg.topic] = payload
            self.log.append((time.monotonic(), msg.topic, payload))

    def get(self, topic):
        with self.lock:
            return self.last.get(topic)

    def wait_for(self, topic, value, timeout):
        """Wait until the latest payload of topic equals value (a set means any of them)."""
        want = value if isinstance(value, (set, list, tuple)) else {value}
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if self.get(topic) in want:
                return True
            time.sleep(0.5)
        return False

    def history(self, topic, since):
        with self.lock:
            return [(t, p) for t, tp, p in self.log if tp == topic and t >= since]

    def configs(self):
        """unique_id -> (component, config dict) of every non-empty discovery config of this add-on."""
        out = {}
        with self.lock:
            items = list(self.last.items())
        for t, p in items:
            parts = t.split("/")
            if len(parts) < 4 or parts[0] != "homeassistant" or parts[-1] != "config" or not p:
                continue
            try:
                cfg = json.loads(p)
            except ValueError:
                continue
            uid = str(cfg.get("unique_id", ""))
            if uid.startswith("srm_presence"):
                out[uid] = (parts[1], cfg)
        return out

    def config(self, uid):
        c = self.configs().get(uid)
        return c[1] if c else None

    def wait_config(self, uid, timeout):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            c = self.config(uid)
            if c:
                return c
            time.sleep(0.5)
        return None

    def events(self, since):
        out = []
        for _, p in self.history(EVENT_TOPIC, since):
            try:
                out.append(json.loads(p))
            except ValueError:
                out.append({"_raw": p})
        return out

    def wait_event(self, since, timeout, **want):
        """First event since `since` whose fields equal `want` (MACs compared case-insensitively)."""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            for e in self.events(since):
                if all(norm(e.get(k)) == norm(v) for k, v in want.items()):
                    return e
            time.sleep(0.5)
        return None


def norm(v):
    return v.lower() if isinstance(v, str) else v


def fresh_gets(broker, topic, wait=3):
    """Messages a brand-new subscriber receives on topic: retained ones arrive at once, so [] = not retained."""
    got = []
    try:
        c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="e2e-fresh-%d" % time.monotonic_ns())
    except AttributeError:  # paho 1.x
        c = mqtt.Client(client_id="e2e-fresh-%d" % time.monotonic_ns())
    c.on_connect = lambda cl, *a: cl.subscribe(topic, qos=1)
    c.on_message = lambda cl, u, m: got.append(m.payload.decode("utf-8", "replace"))
    c.connect(broker, PORT, 30)
    c.loop_start()
    time.sleep(wait)
    c.loop_stop()
    c.disconnect()
    return got


def step(name, ok, detail=""):
    print("%s  %s%s" % ("PASS" if ok else "FAIL", name, (" -- " + detail) if detail else ""), flush=True)
    if not ok:
        FAILED.append(name)
        # CI logs need a token to read; annotations are public.
        print("::error title=e2e FAIL::%s%s" % (name, (" -- " + detail) if detail else ""), flush=True)
    return ok


def control(fake, body):
    req = urllib.request.Request(fake + "/_control", json.dumps(body).encode(), {"Content-Type": "application/json"})
    return json.load(urllib.request.urlopen(req, timeout=10))


def stats(fake):
    return json.load(urllib.request.urlopen(fake + "/_stats", timeout=10))


def avail_topics(cfg):
    av = cfg.get("availability")
    if av is None and cfg.get("availability_topic"):
        return [cfg["availability_topic"]]
    return [a["topic"] for a in (av or [])]


def final(bus):
    ok = bus.wait_for("srm_presence/status", "offline", 30)
    step("add-on stopped: srm_presence/status is offline", ok, "got %r" % bus.get("srm_presence/status"))
    return 0 if ok else 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--broker", default="mosquitto")
    ap.add_argument("--port", type=int, default=1883)
    ap.add_argument("--fake", default="http://fake:8099")
    ap.add_argument("--final", action="store_true")
    a = ap.parse_args()
    global PORT
    PORT = a.port
    bus = Bus(a.broker)
    time.sleep(2)
    if a.final:
        return final(bus)

    # (1) discovery + (A) migration from the 0.1.0 state file: the phone keeps id srm_phone
    end = time.monotonic() + 90
    while time.monotonic() < end:
        cfgs = bus.configs()
        if "srm_presence_phone" in cfgs and len(cfgs) >= 7:
            break
        time.sleep(1)
    cfgs = bus.configs()
    tracker = bus.config("srm_presence_phone")
    ok = tracker is not None
    detail = ""
    if tracker:
        av = avail_topics(tracker)
        ok = (cfgs["srm_presence_phone"][0] == "device_tracker"
              and tracker.get("source_type") == "router" and tracker.get("availability_mode") == "all"
              and len(av) == 2 and "srm_presence/status" in av
              and tracker.get("default_entity_id") == "device_tracker.srm_phone"
              and tracker.get("enabled_by_default") is not False)
        detail = json.dumps({k: tracker.get(k) for k in ("source_type", "availability_mode", "default_entity_id",
                                                         "enabled_by_default")}) + " availability=%s" % av
    step("migration: tracker srm_presence_phone / device_tracker.srm_phone, not disabled by default", ok, detail)
    diag = [u for u, (comp, _) in cfgs.items() if comp in ("sensor", "binary_sensor")]
    step("discovery: 5 diagnostic configs", len(diag) == 5, "found %s" % sorted(diag))
    ev_cfg = bus.config("srm_presence_identity")
    step("discovery: identity event entity",
         bool(ev_cfg) and cfgs.get("srm_presence_identity", ("",))[0] == "event"
         and ev_cfg.get("state_topic") == EVENT_TOPIC
         and set(ev_cfg.get("event_types", [])) == {"identity_followed", "possible_same_device"}
         and ev_cfg.get("default_entity_id") == "event.srm_presence_identity",
         json.dumps(ev_cfg)[:300])
    step("discovery: only the migrated tracker so far",
         [u for u, (comp, _) in cfgs.items() if comp == "device_tracker"] == ["srm_presence_phone"])
    if not tracker:
        return 1
    status_topic = "srm_presence/status"
    source_topic = next(t for t in avail_topics(tracker) if t != status_topic)
    state_topic = tracker["state_topic"]
    attr_topic = tracker.get("json_attributes_topic")
    diag_status_topic = next((c.get("state_topic") for u, (_, c) in cfgs.items()
                              if u == "srm_presence_status"), None)

    # (2) steady state
    step("status online", bus.wait_for(status_topic, "online", 60))
    step("source online", bus.wait_for(source_topic, "online", 60))
    step("tracker home", bus.wait_for(state_topic, "home", 60), "state=%r" % bus.get(state_topic))
    attrs = {}
    if attr_topic:
        for _ in range(20):
            if bus.get(attr_topic):
                break
            time.sleep(0.5)
        try:
            attrs = json.loads(bus.get(attr_topic) or "{}")
        except ValueError:
            attrs = {}
    step("attributes present, no latitude/longitude",
         bool(attrs) and "latitude" not in attrs and "longitude" not in attrs, json.dumps(attrs)[:200])

    def diag_status():
        return bus.get(diag_status_topic) if diag_status_topic else None

    # (3) router down
    t0 = time.monotonic()
    control(a.fake, {"mode": "down"})
    ok = bus.wait_for(source_topic, "offline", BLIND_AFTER + 2 * POLL + 10)
    step("down: source offline within blind_after", ok, "%.0f s" % (time.monotonic() - t0))
    time.sleep(POLL * 2)
    step("down: diagnostic status != ok", diag_status() not in (None, "ok"), "status=%r" % diag_status())
    step("down: tracker never not_home", all(p != "not_home" for _, p in bus.history(state_topic, t0)))

    # (4) back
    control(a.fake, {"mode": "ok"})
    step("ok again: source online", bus.wait_for(source_topic, "online", 60))

    # (5) one hung poll (request timeout 10 s)
    t0 = time.monotonic()
    control(a.fake, {"mode": "hang"})
    time.sleep(11)
    control(a.fake, {"mode": "ok"})
    step("hang: source back online, add-on alive", bus.wait_for(source_topic, "online", 60)
         and bus.get(status_topic) == "online")
    step("hang: tracker never not_home", all(p != "not_home" for _, p in bus.history(state_topic, t0)))

    # (6) one invalid session: exactly one more login. First let the add-on finish recovering from the
    # hang (its re-login can land well after the source is back): logins unchanged for 4 polls.
    before, still_since, end = stats(a.fake)["logins"], time.monotonic(), time.monotonic() + 90
    while time.monotonic() < end and time.monotonic() - still_since < POLL * 4:
        time.sleep(1)
        now_logins = stats(a.fake)["logins"]
        if now_logins != before:
            before, still_since = now_logins, time.monotonic()
    control(a.fake, {"mode": "err105_once"})
    time.sleep(POLL * 4 + 2)
    after = stats(a.fake)["logins"]
    step("err105_once: exactly one re-login", after - before == 1, "logins %d -> %d" % (before, after))
    step("err105_once: tracker still home", bus.get(state_topic) == "home")

    # (7) device leaves
    t0 = time.monotonic()
    control(a.fake, {"online": False})
    ok = bus.wait_for(state_topic, "not_home", 90)
    dt = time.monotonic() - t0
    step("away: not_home within 90 s", ok, "%.0f s" % dt)
    # The last sighting was up to one poll before the switch.
    step("away: not before away_after", dt >= AWAY_AFTER - POLL - 1, "%.0f s" % dt)

    # (8) device returns
    control(a.fake, {"online": True})
    step("back: home within 20 s", bus.wait_for(state_topic, "home", 20))

    # (B) a new client appears: tracker discovered, disabled by default
    def push(clients):
        control(a.fake, {"clients": clients})

    phone1, phone2 = {"mac": "02:00:00:00:00:01", "ip_addr": "10.99.0.5", "hostname": "Phone"}, \
        {"mac": "02:00:00:00:00:02", "ip_addr": "10.99.0.6", "hostname": "Phone"}
    laptop = {"mac": "00:11:22:33:44:01", "ip_addr": "10.99.0.7", "hostname": "Laptop"}
    push([dict(phone1), dict(laptop)])
    c = bus.wait_config("srm_presence_001122334401", POLL * 3 + 10)
    step("laptop: tracker discovered, enabled_by_default false, device_tracker.srm_laptop",
         bool(c) and c.get("enabled_by_default") is False and c.get("default_entity_id") == "device_tracker.srm_laptop",
         json.dumps({k: (c or {}).get(k) for k in ("enabled_by_default", "default_entity_id")}))

    # (C) follow: the phone comes back with a new MAC and the same unique name
    t0 = time.monotonic()
    push([dict(phone1, is_online=False), dict(phone2), dict(laptop)])
    ev = bus.wait_event(t0, POLL * 3 + 10, event_type="identity_followed")
    step("follow: identity_followed phone :01 -> :02, tracker device_tracker.srm_phone",
         bool(ev) and norm(ev.get("old_mac")) == "02:00:00:00:00:01" and norm(ev.get("new_mac")) == "02:00:00:00:00:02"
         and ev.get("tracker") == "device_tracker.srm_phone" and ev.get("name") == "Phone", json.dumps(ev))
    time.sleep(POLL * 2)
    step("follow: no new tracker config for :02", bus.config("srm_presence_020000000002") is None)
    step("follow: phone never not_home, still home",
         all(p != "not_home" for _, p in bus.history(state_topic, t0)) and bus.get(state_topic) == "home")
    step("follow: event is not retained", fresh_gets(a.broker, EVENT_TOPIC) == [])
    ph = [phone1, phone2]

    # (D) duplicate name: "iPhone" is in the router history, so the new one is not followed
    iph10 = {"mac": "02:00:00:00:00:10", "ip_addr": "10.99.0.20", "hostname": "iPhone", "is_online": False}
    iph11 = {"mac": "02:00:00:00:00:11", "ip_addr": "10.99.0.21", "hostname": "iPhone"}
    iph12 = {"mac": "02:00:00:00:00:12", "ip_addr": "10.99.0.22", "hostname": "iPhone"}
    base = [dict(ph[0], is_online=False), dict(ph[1]), dict(laptop)]
    t0 = time.monotonic()
    push(base + [iph10, iph11])
    c = bus.wait_config("srm_presence_020000000011", POLL * 3 + 10)
    step("iPhone: online :11 gets a tracker, history-only :10 does not",
         bool(c) and bus.config("srm_presence_020000000010") is None, json.dumps((c or {}).get("default_entity_id")))
    t0 = time.monotonic()
    push(base + [iph10, dict(iph11, is_online=False), iph12])
    ev = bus.wait_event(t0, POLL * 3 + 10, event_type="possible_same_device")
    step("iPhone: possible_same_device (name_not_unique) for :12",
         bool(ev) and ev.get("reason") == "name_not_unique" and norm(ev.get("new_mac")) == "02:00:00:00:00:12"
         and norm(ev.get("old_mac")) in (None, "02:00:00:00:00:11"), json.dumps(ev))
    c = bus.wait_config("srm_presence_020000000012", POLL * 3 + 10)
    step("iPhone: :12 got its own tracker (not followed)",
         bool(c) and str(c.get("default_entity_id", "")).startswith("device_tracker.srm_iphone")
         and c.get("default_entity_id") != "device_tracker.srm_iphone",
         json.dumps((c or {}).get("default_entity_id")))
    base += [iph10, dict(iph11, is_online=False), iph12]

    # (E) pending: same name while the old MAC is still online, then the old one leaves
    tab20 = {"mac": "02:00:00:00:00:20", "ip_addr": "10.99.0.30", "hostname": "Tablet"}
    tab21 = {"mac": "02:00:00:00:00:21", "ip_addr": "10.99.0.31", "hostname": "Tablet"}
    push(base + [tab20])
    c = bus.wait_config("srm_presence_020000000020", POLL * 3 + 10)
    step("tablet: :20 has a tracker", bool(c), json.dumps((c or {}).get("default_entity_id")))
    t0 = time.monotonic()
    push(base + [tab20, tab21])
    time.sleep(POLL * 2 + 2)  # shorter than away_after, so the pending window is still open
    step("pending: no event and no tracker for :21 while :20 is online",
         not any(norm(e.get("new_mac")) == "02:00:00:00:00:21" for e in bus.events(t0))
         and bus.config("srm_presence_020000000021") is None)
    t0 = time.monotonic()
    push(base + [dict(tab20, is_online=False), tab21])
    ev = bus.wait_event(t0, AWAY_AFTER, event_type="identity_followed", new_mac="02:00:00:00:00:21")
    step("pending: :20 leaves -> identity_followed :20 -> :21 within away_after",
         bool(ev) and norm(ev.get("old_mac")) == "02:00:00:00:00:20" and ev.get("tracker") == "device_tracker.srm_tablet",
         json.dumps(ev))
    time.sleep(POLL * 2)
    step("pending: still no tracker for :21", bus.config("srm_presence_020000000021") is None)
    control(a.fake, {"clients": [dict(phone2)]})  # leave a sane list for the router-failure steps

    # (9) wrong password: backoff
    before = stats(a.fake)["login_failures"]
    control(a.fake, {"mode": "bad_password"})
    ok = bus.wait_for(source_topic, "offline", BLIND_AFTER + 2 * POLL + 20)
    step("bad_password: source offline", ok)
    time.sleep(60)
    fails = stats(a.fake)["login_failures"] - before
    step("bad_password: at most 1 login failure (backoff)", fails <= 1, "%d failures" % fails)
    control(a.fake, {"mode": "ok"})

    print("FAILED: %s" % FAILED if FAILED else "all steps passed")
    if not FAILED:
        print("::notice title=e2e::all steps passed", flush=True)
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
