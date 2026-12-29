"""Wiring: Supervisor MQTT credentials, poll loop, publishing, persistence, shutdown."""
import json
import logging
import os
import signal
import threading
import time
import urllib.request
from collections.abc import Callable
from typing import Any, Protocol

from . import mqtt_out
from .config import ConfigError, Options, load
from .logic import Changes, Presence
from .probe import probe
from .srm import SrmClient, SrmError

log = logging.getLogger("srm_presence")

SAVE_EVERY = 60  # seconds between state-file writes when only last_seen moved
HEARTBEAT = 300  # seconds between diag publishes when nothing changed
WARN_EVERY = 60  # seconds between repeated warnings for the same failure kind


class Publisher(Protocol):
    generation: int

    def publish(self, topic: str, payload: str) -> None: ...
    def close(self) -> None: ...


def load_state(path: str) -> dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        log.warning("state file unreadable, starting empty")
        return {}
    return data if isinstance(data, dict) else {}


def save_state(path: str, data: dict[str, Any]) -> None:
    tmp = f"{path}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
        os.replace(tmp, path)
    except OSError as err:
        log.warning("cannot persist state: %s", type(err).__name__)


class Service:
    def __init__(
        self,
        opts: Options,
        srm: Any,
        presence: Presence,
        publisher: Publisher,
        version: str,
        state_path: str,
        removed: list[str],
        clock: Callable[[], float] = time.time,
        probe_fn: Callable[[str, str], str] = probe,
    ):
        self._opts = opts
        self._srm = srm
        self._presence = presence
        self._pub = publisher
        self._version = version
        self._state_path = state_path
        self._removed = removed
        self._clock = clock
        self._probe = probe_fn
        self._seen_generation = -1
        self._last_save = 0.0
        self._warned: tuple[str, float] | None = None
        self._diag_key: tuple | None = None
        self._diag_time = 0.0

    # -- loop ---------------------------------------------------------------

    def run(self, wait: Callable[[float], bool]) -> None:
        """`wait(seconds)` sleeps and returns True when asked to stop."""
        try:
            stop = False
            while not stop:
                start = self._clock()
                self.run_once()
                stop = wait(max(0.0, start + self._opts.poll_interval - self._clock()))
        finally:
            self._persist(force=True)
            self._pub.close()

    def run_once(self) -> None:
        if self._pub.generation != self._seen_generation:
            self._seen_generation = self._pub.generation
            self._publish_all()
        now = self._clock()
        try:
            clients = self._srm.get_devices()
        except SrmError as err:
            self._failed(err, now)
            return
        self._recovered()
        changes = self._presence.on_poll_ok(clients, now)
        self._apply(changes)
        if changes.recheck:
            self._recheck(changes.recheck)
        self._publish_diag()
        self._persist(force=bool(changes.devices))
        log.debug("poll ok: %d clients online", self._presence.online_clients)

    # -- steps --------------------------------------------------------------

    def _failed(self, err: SrmError, now: float) -> None:
        changes = self._presence.on_poll_failed(err.kind, str(err), now)
        self._warn(err)
        self._apply(changes)
        self._publish_diag()

    def _warn(self, err: SrmError) -> None:
        now = self._clock()
        if self._warned is None or self._warned[0] != err.kind or now - self._warned[1] >= WARN_EVERY:
            log.warning("router poll failed (%s): %s", err.kind, err)
            self._warned = (err.kind, now)

    def _recovered(self) -> None:
        if self._warned is not None:
            log.info("router poll recovered")
            self._warned = None

    def _recheck(self, ids: list[str]) -> None:
        probes: dict[str, str] = {}
        if self._opts.probe:
            for dev_id in ids:
                dev = self._presence.devices[dev_id]
                if dev.last_ip and not dev.extra:
                    probes[dev_id] = self._probe(dev.last_ip, dev.mac)
                    log.debug("probe %s %s -> %s", dev_id, dev.last_ip, probes[dev_id])
        try:
            clients = self._srm.get_devices()
        except SrmError as err:
            self._failed(err, self._clock())
            return
        self._apply(self._presence.on_recheck(ids, probes, clients, self._clock()))

    def _apply(self, changes: Changes) -> None:
        for dev_id, old, new, seen_by in changes.transitions:
            log.info("%s: %s -> %s (seen by %s)", dev_id, old, new, seen_by)
        if changes.source:
            log.info("router source %s", changes.source)
            self._pub.publish(mqtt_out.SOURCE_TOPIC, changes.source)
        for dev_id in changes.new:
            self._publish_discovery(dev_id)
        for dev_id in changes.devices:
            self._publish_device(dev_id)

    # -- publishing ---------------------------------------------------------

    def _publish_discovery(self, dev_id: str) -> None:
        dev = self._presence.devices[dev_id]
        self._pub.publish(
            mqtt_out.tracker_config_topic(dev_id),
            mqtt_out.tracker_config(dev_id, dev.name, self._version, dev.extra),
        )

    def _publish_device(self, dev_id: str) -> None:
        dev = self._presence.devices[dev_id]
        if dev.state is None:
            return
        self._pub.publish(mqtt_out.tracker_topic(dev_id, "state"), dev.state)
        self._pub.publish(mqtt_out.tracker_topic(dev_id, "attributes"), mqtt_out.attributes_payload(dev))

    def _publish_diag(self, force: bool = False) -> None:
        """Only on change or heartbeat: last_poll moves every poll and would write a recorder row each time."""
        diag = self._presence.diag()
        key = (diag["status"], diag["error"], diag["probe"], diag["router_misses"], diag["last_poll"] is not None)
        now = self._clock()
        if not force and key == self._diag_key and now - self._diag_time < HEARTBEAT:
            return
        self._diag_key, self._diag_time = key, now
        self._pub.publish(mqtt_out.DIAG_TOPIC, mqtt_out.diag_payload(diag))

    def _publish_all(self) -> None:
        for topic, payload in mqtt_out.diag_configs(self._version).items():
            self._pub.publish(topic, payload)
        for dev_id in self._removed:
            self._pub.publish(mqtt_out.tracker_config_topic(dev_id), "")
            self._pub.publish(mqtt_out.tracker_topic(dev_id, "state"), "")
            self._pub.publish(mqtt_out.tracker_topic(dev_id, "attributes"), "")
        self._removed = []
        for dev_id in self._presence.devices:
            self._publish_discovery(dev_id)
            self._publish_device(dev_id)
        if self._presence.source_online is not None:
            self._pub.publish(mqtt_out.SOURCE_TOPIC, "online" if self._presence.source_online else "offline")
        self._publish_diag(force=True)

    def _persist(self, force: bool = False) -> None:
        now = self._clock()
        if force or now - self._last_save >= SAVE_EVERY:
            save_state(self._state_path, self._presence.to_dict())
            self._last_save = now


def fetch_mqtt(supervisor_url: str, token: str) -> dict[str, Any]:
    request = urllib.request.Request(
        f"{supervisor_url}/services/mqtt", headers={"Authorization": f"Bearer {token}"}
    )
    with urllib.request.urlopen(request, timeout=10) as resp:
        body = json.load(resp)
    if body.get("result") != "ok":
        raise ValueError("supervisor refused")
    return body["data"]


def main() -> int:
    options_path = os.environ.get("SRM_PRESENCE_OPTIONS", "/data/options.json")
    try:
        opts = load(options_path)
    except ConfigError as err:
        print(f"Invalid configuration: {err}", flush=True)
        return 1
    logging.basicConfig(
        level=logging.DEBUG if opts.log_level == "debug" else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    state_path = os.environ.get("SRM_PRESENCE_STATE", "/data/state.json")
    version = os.environ.get("BUILD_VERSION", "dev")
    presence = Presence(
        [(d.id, d.name, d.mac) for d in opts.devices],
        opts.away_after, opts.blind_after, opts.probe, opts.expose_all_clients,
    )
    removed = presence.restore(load_state(state_path))

    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())

    supervisor = os.environ.get("SRM_PRESENCE_SUPERVISOR_URL", "http://supervisor")
    token = os.environ.get("SUPERVISOR_TOKEN", "")
    creds = None
    while creds is None:
        try:
            creds = fetch_mqtt(supervisor, token)
        except (OSError, ValueError, KeyError) as err:
            log.warning("MQTT service not available (%s), retrying in 30 s", type(err).__name__)
            if stop.wait(30):
                return 0
    publisher = mqtt_out.Publisher(
        creds["host"], int(creds["port"]), creds.get("username"), creds.get("password"), bool(creds.get("ssl")),
    )
    publisher.start()
    srm = SrmClient(opts.host, opts.port, opts.https, opts.verify_ssl, opts.username, opts.password)
    Service(opts, srm, presence, publisher, version, state_path, removed).run(stop.wait)
    return 0
