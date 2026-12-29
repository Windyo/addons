"""Presence state machine and identity model. Pure: no I/O, time is passed in (epoch seconds)."""
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

log = logging.getLogger("srm_presence")

ATTR_KEYS = ("hostname", "connection", "band", "mesh_node_id", "is_wireless")
STATE_VERSION = 2
SLUG_MAX = 40
MAC_LIKE_RE = re.compile(r"^[0-9a-fA-F]{12}$")


def iso(epoch: float | None) -> str | None:
    if epoch is None:
        return None
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat(timespec="seconds")


def mac_like(name: str) -> bool:
    """A name that is just a MAC address: 12 hex characters once `:`, `-` and `.` are removed."""
    return bool(MAC_LIKE_RE.match(re.sub(r"[:\-.]", "", name)))


def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")[:SLUG_MAX].strip("_")


def _hostname(rec: dict[str, Any]) -> str:
    value = rec.get("hostname")
    return value.strip() if isinstance(value, str) else ""


@dataclass
class Tracker:
    key: str
    object_id: str
    mac: str
    router_name: str | None = None
    mac_history: list[dict[str, str]] = field(default_factory=list)  # [{"mac", "until"}]
    state: str | None = None
    last_seen: float | None = None
    last_ip: str | None = None
    seen_by: str | None = None
    router_misses: int = 0
    attrs: dict[str, Any] = field(default_factory=dict)
    migrated: bool = False  # restored from 0.1.0 state: its registry entry may already be enabled
    name_confirmed: bool = True  # router_name came from the router (False: the 0.1.0 option name)

    @property
    def unique_id(self) -> str:
        return f"srm_presence_{self.key}"

    @property
    def display_name(self) -> str:
        return self.router_name or self.mac

    @property
    def entity_id(self) -> str:
        return f"device_tracker.{self.object_id}"

    def signature(self) -> tuple:
        """What is published except last_seen, which moves every poll."""
        return (self.state, self.last_ip, self.seen_by, self.router_misses, self.mac, self.router_name,
                len(self.mac_history), tuple(sorted(self.attrs.items())))


@dataclass
class Changes:
    devices: list[str] = field(default_factory=list)  # keys whose published payload changed
    new: list[str] = field(default_factory=list)  # keys created in this call (discovery needed)
    renamed: list[str] = field(default_factory=list)  # keys whose device name changed (discovery again)
    events: list[dict[str, Any]] = field(default_factory=list)  # identity event payloads
    source: str | None = None  # "online"/"offline" when the source availability flipped
    recheck: list[str] = field(default_factory=list)
    transitions: list[tuple[str, str | None, str | None, str | None]] = field(default_factory=list)


class Presence:
    def __init__(self, away_after: float, blind_after: float, probe_enabled: bool):
        self.trackers: dict[str, Tracker] = {}
        self._index: dict[str, str] = {}  # current MAC -> key
        self._pending: dict[str, float] = {}  # candidate MAC -> first sighting (not persisted)
        self._away_after = away_after
        self._blind_after = blind_after
        self.probe_status = "ok" if probe_enabled else "off"
        self.source_online: bool | None = None
        self.router_misses = 0
        self.last_poll: float | None = None
        self.online_clients = 0
        self.error_kind: str | None = None
        self.error_message: str | None = None
        self._first_failure: float | None = None

    # -- inputs -------------------------------------------------------------

    def on_poll_ok(self, clients: list[dict[str, Any]], now: float) -> Changes:
        before, names = self._snapshot()
        changes = Changes()
        online = self._ingest(clients, now, changes)
        for trk in self.trackers.values():
            if trk.key in online or trk.state == "not_home":
                continue
            if trk.last_seen is None or now - trk.last_seen >= self._away_after:
                changes.recheck.append(trk.key)
        self._finish(before, names, changes)
        return changes

    def on_poll_failed(self, kind: str, message: str, now: float) -> Changes:
        changes = Changes()
        self.error_kind, self.error_message = kind, message
        if self._first_failure is None:
            self._first_failure = now
        if now - self._first_failure >= self._blind_after and self.source_online is not False:
            self.source_online = False
            changes.source = "offline"
        return changes

    def on_recheck(
        self, keys: list[str], probes: dict[str, str], clients: list[dict[str, Any]], now: float,
        deferred: frozenset[str] | set[str] = frozenset(),
    ) -> Changes:
        """Fresh router query after the probes. `probes` maps key -> seen/not_seen/unavailable (absent: not run).
        `deferred` keys had no probe budget this poll: they stay as they are and come up again next poll."""
        before, names = self._snapshot()
        changes = Changes()
        online = self._ingest(clients, now, changes)
        if probes:
            self.probe_status = "unavailable" if "unavailable" in probes.values() else "ok"
        for key in keys:
            trk = self.trackers[key]
            if key in online or key in deferred:
                continue
            if probes.get(key) == "seen":
                trk.last_seen, trk.seen_by = now, "probe"
                trk.router_misses += 1
                self.router_misses += 1
                self._set_state(trk, "home", changes)
            else:
                self._set_state(trk, "not_home", changes)
        self._finish(before, names, changes)
        return changes

    # -- outputs ------------------------------------------------------------

    def status(self) -> str:
        if self.error_kind:
            return self.error_kind
        return "probe_unavailable" if self.probe_status == "unavailable" else "ok"

    def diag(self) -> dict[str, Any]:
        return {
            "status": self.status(),
            "last_poll": self.last_poll,
            "online_clients": self.online_clients,
            "router_misses": self.router_misses,
            "error": self.error_message,
            "probe": self.probe_status,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": STATE_VERSION,
            "router_misses": self.router_misses,
            "trackers": {
                t.key: {
                    "object_id": t.object_id, "router_name": t.router_name, "mac": t.mac,
                    "mac_history": t.mac_history, "state": t.state, "last_seen": t.last_seen,
                    "last_ip": t.last_ip, "seen_by": t.seen_by, "router_misses": t.router_misses,
                    "attrs": t.attrs, "migrated": t.migrated, "name_confirmed": t.name_confirmed,
                }
                for t in self.trackers.values()
            },
        }

    def restore(self, saved: dict[str, Any]) -> None:
        """Apply persisted state (v2, or v1 from 0.1.0). Unknown or corrupt: start empty with a warning."""
        if not saved:
            return
        try:
            version = saved.get("version")
            if version == STATE_VERSION and isinstance(saved.get("trackers"), dict):
                entries = [(k, v, False) for k, v in saved["trackers"].items()]
            elif version is None and isinstance(saved.get("devices"), dict):
                entries = [(k, v, True) for k, v in saved["devices"].items()]
            else:
                log.warning("state file has an unknown format, starting empty")
                return
            misses = int(saved.get("router_misses", 0))
        except (TypeError, ValueError, AttributeError):
            log.warning("state file is corrupt, starting empty")
            return
        self.router_misses = misses
        for key, raw, v1 in entries:
            try:
                trk = self._restore_one(str(key), raw, v1)
            except (KeyError, TypeError, ValueError, AttributeError):
                log.warning("state entry '%s' is corrupt, skipped", key)
                continue
            if trk.mac in self._index or trk.key in self.trackers:
                log.warning("state entry '%s' duplicates another tracker, skipped", key)
                continue
            self.trackers[trk.key] = trk
            self._index[trk.mac] = trk.key

    # -- internals ----------------------------------------------------------

    @staticmethod
    def _restore_one(key: str, raw: dict[str, Any], v1: bool) -> Tracker:
        mac = str(raw["mac"]).lower()
        if v1:
            name = raw.get("name")
            trk = Tracker(key, "srm_" + key, mac, router_name=str(name) if name else None,
                          migrated=True, name_confirmed=False)
        else:
            history = [{"mac": str(h["mac"]).lower(), "until": str(h["until"])} for h in raw.get("mac_history", [])]
            trk = Tracker(key, str(raw["object_id"]), mac, router_name=raw.get("router_name"), mac_history=history,
                          migrated=bool(raw.get("migrated", False)),
                          name_confirmed=bool(raw.get("name_confirmed", True)))
        trk.state = raw.get("state")
        trk.last_seen = raw.get("last_seen")
        trk.last_ip = raw.get("last_ip")
        trk.seen_by = raw.get("seen_by")
        trk.router_misses = int(raw.get("router_misses", 0))
        trk.attrs = {k: v for k, v in raw.get("attrs", {}).items() if k in ATTR_KEYS}
        return trk

    def _snapshot(self) -> tuple[dict[str, tuple], dict[str, str]]:
        return ({k: t.signature() for k, t in self.trackers.items()},
                {k: t.display_name for k, t in self.trackers.items()})

    def _finish(self, before: dict[str, tuple], names: dict[str, str], changes: Changes) -> None:
        for key, trk in self.trackers.items():
            if before.get(key) != trk.signature():
                changes.devices.append(key)
            if key in names and names[key] != trk.display_name:
                changes.renamed.append(key)

    def _set_state(self, trk: Tracker, state: str, changes: Changes) -> None:
        if trk.state != state:
            changes.transitions.append((trk.key, trk.state, state, trk.seen_by))
            trk.state = state

    def _ingest(self, clients: list[dict[str, Any]], now: float, changes: Changes) -> set[str]:
        """Successful router answer: source online, update trackers, handle new MACs. Returns keys seen online."""
        self.last_poll = now
        self.error_kind = self.error_message = self._first_failure = None
        if self.source_online is not True:
            self.source_online = True
            changes.source = "online"
        by_mac = {c["mac"]: c for c in clients}
        self.online_clients = sum(1 for c in clients if c.get("is_online"))
        online: set[str] = set()
        for trk in self.trackers.values():
            rec = by_mac.get(trk.mac)
            if rec is not None:
                self._observe(trk, rec, now, changes, online)
        self._candidates(by_mac, online, now, changes)
        return online

    def _observe(self, trk: Tracker, rec: dict[str, Any], now: float, changes: Changes, online: set[str]) -> None:
        name = _hostname(rec)
        if name and (name != trk.router_name or not trk.name_confirmed):
            trk.router_name, trk.name_confirmed = name, True
        is_online = bool(rec.get("is_online"))
        ip = rec.get("ip_addr")
        if ip and (is_online or trk.last_ip is None):
            trk.last_ip = ip
        trk.attrs.update({k: rec[k] for k in ATTR_KEYS if k in rec})
        if is_online:
            online.add(trk.key)
            trk.last_seen, trk.seen_by = now, "router"
            self._set_state(trk, "home", changes)

    # -- identity -----------------------------------------------------------

    def _candidates(self, by_mac: dict[str, dict[str, Any]], online: set[str], now: float, changes: Changes) -> None:
        """MACs online without a tracker: follow an announced name, wait, or create a tracker."""
        cands = [m for m, r in by_mac.items() if r.get("is_online") and m not in self._index]
        self._pending = {m: t for m, t in self._pending.items() if m in cands}
        name_macs: dict[str, set[str]] = {}
        for mac, rec in by_mac.items():
            if _hostname(rec):
                name_macs.setdefault(_hostname(rec), set()).add(mac)
        named: dict[str, list[Tracker]] = {}  # decided on the trackers that existed before this poll's candidates
        for trk in self.trackers.values():
            if trk.router_name and trk.name_confirmed:
                named.setdefault(trk.router_name, []).append(trk)
        for mac in cands:
            rec = by_mac[mac]
            name = _hostname(rec)
            owners = named.get(name, [])
            if not name or mac_like(name) or not owners:  # (a) fails: nothing to follow, nothing to flag
                self._create(mac, rec, now, changes, online)
                continue
            if len(owners) > 1:  # several trackers hold the name: ambiguous, flag it
                self._create(mac, rec, now, changes, online, ("name_not_unique", None))
                continue
            old = owners[0]
            known = {mac, old.mac} | {h["mac"] for h in old.mac_history}
            if name_macs.get(name, set()) - known:  # (c)
                self._create(mac, rec, now, changes, online, ("name_not_unique", old.mac))
            elif old.key not in online:  # (b)
                self._follow(old, mac, rec, now, changes, online)
            elif now - self._pending.setdefault(mac, now) >= self._away_after:
                self._create(mac, rec, now, changes, online, ("old_mac_online", old.mac))
            else:
                log.debug("candidate %s announces '%s' held by %s: pending", mac, name, old.object_id)

    def _follow(self, trk: Tracker, mac: str, rec: dict[str, Any], now: float, changes: Changes,
                online: set[str]) -> None:
        old_mac = trk.mac
        trk.mac_history.append({"mac": old_mac, "until": iso(now) or ""})
        del self._index[old_mac]
        trk.mac = mac
        self._index[mac] = trk.key
        self._pending.pop(mac, None)
        trk.last_ip = None  # the old IP belonged to the old MAC; _observe sets the new one
        self._observe(trk, rec, now, changes, online)
        changes.events.append(self._event("identity_followed", trk, old_mac, mac, None))
        log.info("%s: follows '%s' from %s to %s", trk.entity_id, trk.router_name, old_mac, mac)

    def _create(self, mac: str, rec: dict[str, Any], now: float, changes: Changes, online: set[str],
                same_device: tuple[str, str | None] | None = None) -> None:
        name = _hostname(rec)
        mac12 = mac.replace(":", "")
        key, count = mac12, 1
        while key in self.trackers:  # the MAC of a tracker that moved on came back as a new device
            count += 1
            key = f"{mac12}_{count}"
        base = slug(name) if name and not mac_like(name) else ""
        object_id = f"srm_{base}" if base else f"srm_{mac12}"
        used = {t.object_id for t in self.trackers.values()}
        if object_id in used:
            object_id += f"_{mac12[-4:]}"
        while object_id in used:
            object_id += "_x"
        trk = Tracker(key, object_id, mac, router_name=name or None)
        self.trackers[key] = trk
        self._index[mac] = key
        self._pending.pop(mac, None)
        changes.new.append(key)
        self._observe(trk, rec, now, changes, online)
        if same_device:
            reason, old_mac = same_device
            changes.events.append(self._event("possible_same_device", trk, old_mac, mac, reason))
            log.info("%s: new device '%s' may be the same as %s (%s)", trk.entity_id, name, old_mac, reason)
        else:
            log.info("%s: new client %s '%s'", trk.entity_id, mac, name)

    @staticmethod
    def _event(kind: str, trk: Tracker, old_mac: str | None, new_mac: str, reason: str | None) -> dict[str, Any]:
        return {"event_type": kind, "name": trk.router_name, "old_mac": old_mac, "new_mac": new_mac,
                "tracker": trk.entity_id, "reason": reason}
