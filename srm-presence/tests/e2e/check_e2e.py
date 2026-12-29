#!/usr/bin/env python3
"""End-to-end scenario for the srm-presence add-on, run against fake_srm.py and mosquitto.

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
        self.c.connect(broker, 1883, 30)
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
        with self.lock:
            return {t: p for t, p in self.last.items() if t.startswith("homeassistant/") and t.endswith("/config") and "srm_presence" in t and p}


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
    ap.add_argument("--fake", default="http://fake:8099")
    ap.add_argument("--final", action="store_true")
    a = ap.parse_args()
    bus = Bus(a.broker)
    time.sleep(2)
    if a.final:
        return final(bus)

    # (1) discovery
    end = time.monotonic() + 90
    cfgs = {}
    while time.monotonic() < end:
        cfgs = {t: json.loads(p) for t, p in bus.configs().items()}
        if len(cfgs) >= 6:
            break
        time.sleep(1)
    tracker = next((c for t, c in cfgs.items() if "/device_tracker/" in t and "srm_presence_phone" in t), None)
    ok = tracker is not None
    detail = ""
    if tracker:
        av = avail_topics(tracker)
        ok = (tracker.get("source_type") == "router" and tracker.get("availability_mode") == "all"
              and len(av) == 2 and "srm_presence/status" in av
              and tracker.get("default_entity_id") == "device_tracker.srm_phone")
        detail = json.dumps({k: tracker.get(k) for k in ("source_type", "availability_mode", "default_entity_id")}) + " availability=%s" % av
    step("discovery: device_tracker srm_presence_phone", ok, detail)
    diag = [t for t in cfgs if "/device_tracker/" not in t]
    step("discovery: 5 diagnostic configs", len(diag) == 5, "found %s" % sorted(diag))
    if not tracker:
        return 1
    status_topic = "srm_presence/status"
    source_topic = next(t for t in avail_topics(tracker) if t != status_topic)
    state_topic = tracker["state_topic"]
    attr_topic = tracker.get("json_attributes_topic")
    diag_status_topic = next((c.get("state_topic") for t, c in cfgs.items()
                              if t.endswith("srm_presence_status/config")), None)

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
