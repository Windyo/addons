"""Wiring: Supervisor MQTT credentials, poll loop, publishing, persistence, shutdown."""
import json
import logging
import os
import signal
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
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
PROBE_WORKERS = 8  # concurrent probes
PROBE_BUDGET = 16  # probes per poll; the rest are deferred to the next poll


class Publisher(Protocol):
    generation: int

    def publish(self, topic: str, payload: str, retain: bool = True) -> None: ...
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
    if not isinstance(data, dict):
        log.warning("state file has an unknown format, starting empty")
        return {}
    return data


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
        clock: Callable[[], float] = time.time,
        probe_fn: Callable[[str, str], str] = probe,
    ):
        self._opts = opts
        self._srm = srm
        self._presence = presence
        self._pub = publisher
        self._version = version
        self._state_path = state_path
        self._pool = ThreadPoolExecutor(max_workers=PROBE_WORKERS, thread_name_prefix="probe")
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
            self._pool.shutdown(wait=False, cancel_futures=True)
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

    def _run_probe(self, ip: str, mac: str) -> str:
        try:
            return self._probe(ip, mac)
        except Exception:  # a probe must never take the poll loop down
            log.exception("probe crashed")
            return "unavailable"

    def _recheck(self, keys: list[str]) -> None:
        probes: dict[str, str] = {}
        deferred: set[str] = set()
        if self._opts.probe:
            todo = [k for k in keys if self._presence.trackers[k].last_ip]
            run, deferred = todo[:PROBE_BUDGET], set(todo[PROBE_BUDGET:])
            targets = [(k, self._presence.trackers[k].last_ip, self._presence.trackers[k].mac) for k in run]
            results = self._pool.map(lambda t: self._run_probe(t[1], t[2]), targets)
            for (key, ip, _mac), result in zip(targets, results):
                probes[key] = result
                log.debug("probe %s %s -> %s", self._presence.trackers[key].entity_id, ip, result)
            if deferred:
                log.info("%d recheck(s) deferred to the next poll (probe budget %d)", len(deferred), PROBE_BUDGET)
        try:
            clients = self._srm.get_devices()
        except SrmError as err:
            self._failed(err, self._clock())
            return
        self._apply(self._presence.on_recheck(keys, probes, clients, self._clock(), deferred))

    def _apply(self, changes: Changes) -> None:
        for key, old, new, seen_by in changes.transitions:
            log.info("%s: %s -> %s (seen by %s)", self._presence.trackers[key].entity_id, old, new, seen_by)
        if changes.source:
            log.info("router source %s", changes.source)
            self._pub.publish(mqtt_out.SOURCE_TOPIC, changes.source)
        for key in dict.fromkeys(changes.new + changes.renamed):
            self._publish_discovery(key)
        for key in changes.devices:
            self._publish_device(key)
        for event in changes.events:
            self._pub.publish(mqtt_out.EVENT_TOPIC, json.dumps(event), retain=False)

    # -- publishing ---------------------------------------------------------

    def _publish_discovery(self, key: str) -> None:
        trk = self._presence.trackers[key]
        self._pub.publish(mqtt_out.tracker_config_topic(key), mqtt_out.tracker_config(trk, self._version))

    def _publish_device(self, key: str) -> None:
        trk = self._presence.trackers[key]
        if trk.state is None:
            return
        self._pub.publish(mqtt_out.tracker_topic(key, "state"), trk.state)
        self._pub.publish(mqtt_out.tracker_topic(key, "attributes"), mqtt_out.attributes_payload(trk))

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
        topic, payload = mqtt_out.event_config(self._version)
        self._pub.publish(topic, payload)
        for key in self._presence.trackers:
            self._publish_discovery(key)
            self._publish_device(key)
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
    try:
        with urllib.request.urlopen(request, timeout=10) as resp:
            body = json.load(resp)
    except urllib.error.HTTPError as err:
        # Error bodies are {"result": "error", "message": ...}; only success bodies carry credentials.
        raise ValueError(f"HTTP {err.code}: {_error_message(err)}") from err
    if body.get("result") != "ok":
        raise ValueError(f"supervisor refused: {body.get('message', '')}")
    return body["data"]


def _error_message(err: urllib.error.HTTPError) -> str:
    try:
        raw = err.read(500)
    except OSError:
        return err.reason or ""
    try:
        return str(json.loads(raw).get("message", ""))
    except (ValueError, AttributeError):
        return raw.decode("utf-8", "replace").strip()[:200]


def mqtt_settings(opts: Options, stop: threading.Event) -> dict[str, Any] | None:
    """The login from the options when set, else the Supervisor's MQTT service (retried). None when asked to stop."""
    if opts.mqtt_username:
        log.info("MQTT broker %s:%d, login from the options", opts.mqtt_host, opts.mqtt_port)
        return {"host": opts.mqtt_host, "port": opts.mqtt_port, "username": opts.mqtt_username,
                "password": opts.mqtt_password, "ssl": False}
    supervisor = os.environ.get("SRM_PRESENCE_SUPERVISOR_URL", "http://supervisor")
    token = os.environ.get("SUPERVISOR_TOKEN", "")
    if not token:
        log.warning("SUPERVISOR_TOKEN is not set: the Supervisor will refuse the MQTT service request")
    while True:
        try:
            creds = fetch_mqtt(supervisor, token)
            log.info("MQTT broker %s:%s, login from the Supervisor's MQTT service", creds["host"], creds["port"])
            return creds
        except (OSError, ValueError, KeyError) as err:
            log.warning("MQTT service not available (%s: %s), retrying in 30 s", type(err).__name__, err)
            if stop.wait(30):
                return None


def main() -> int:
    options_path = os.environ.get("SRM_PRESENCE_OPTIONS", "/data/options.json")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        opts = load(options_path)
    except ConfigError as err:
        print(f"Invalid configuration: {err}", flush=True)
        return 1
    logging.getLogger().setLevel(logging.DEBUG if opts.log_level == "debug" else logging.INFO)
    state_path = os.environ.get("SRM_PRESENCE_STATE", "/data/state.json")
    version = os.environ.get("BUILD_VERSION", "dev")
    presence = Presence(opts.away_after, opts.blind_after, opts.probe)
    presence.restore(load_state(state_path))

    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())

    creds = mqtt_settings(opts, stop)
    if creds is None:
        return 0
    publisher = mqtt_out.Publisher(
        creds["host"], int(creds["port"]), creds.get("username"), creds.get("password"), bool(creds.get("ssl")),
    )
    publisher.start()
    srm = SrmClient(opts.host, opts.port, opts.https, opts.verify_ssl, opts.username, opts.password)
    Service(opts, srm, presence, publisher, version, state_path).run(stop.wait)
    return 0
