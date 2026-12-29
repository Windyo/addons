"""Presence state machine. Pure: no I/O, time is passed in (epoch seconds)."""
from dataclasses import dataclass, field
from typing import Any

ATTR_KEYS = ("hostname", "connection", "band", "mesh_node_id", "is_wireless")


@dataclass
class Device:
    id: str
    name: str
    mac: str
    extra: bool = False
    state: str | None = None
    last_seen: float | None = None
    last_ip: str | None = None
    seen_by: str | None = None
    router_misses: int = 0
    attrs: dict[str, Any] = field(default_factory=dict)

    def signature(self) -> tuple:
        """What is published except last_seen, which moves every poll."""
        return (self.state, self.last_ip, self.seen_by, self.router_misses, tuple(sorted(self.attrs.items())))


@dataclass
class Changes:
    devices: list[str] = field(default_factory=list)  # ids whose published payload changed
    new: list[str] = field(default_factory=list)  # ids created from expose_all_clients
    source: str | None = None  # "online"/"offline" when the source availability flipped
    recheck: list[str] = field(default_factory=list)
    transitions: list[tuple[str, str | None, str | None, str | None]] = field(default_factory=list)


def is_global_mac(mac: str) -> bool:
    """Globally administered = bit 0x02 of the first octet clear (random MACs set it)."""
    try:
        return int(mac.split(":")[0], 16) & 0x02 == 0
    except ValueError:
        return False


class Presence:
    def __init__(
        self,
        configured: list[tuple[str, str, str]],
        away_after: float,
        blind_after: float,
        probe_enabled: bool,
        expose_all: bool,
    ):
        self.devices: dict[str, Device] = {i: Device(i, n, m) for i, n, m in configured}
        self._away_after = away_after
        self._blind_after = blind_after
        self._expose_all = expose_all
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
        before = self._signatures()
        changes = Changes()
        online = self._ingest(clients, now, changes)
        for dev in self.devices.values():
            if dev.id in online or dev.state == "not_home":
                continue
            if dev.last_seen is None or now - dev.last_seen >= self._away_after:
                changes.recheck.append(dev.id)
        self._finish(before, changes)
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
        self, ids: list[str], probes: dict[str, str], clients: list[dict[str, Any]], now: float
    ) -> Changes:
        """Fresh router query after the probes. `probes` maps id -> seen/not_seen/unavailable (absent: not run)."""
        before = self._signatures()
        changes = Changes()
        online = self._ingest(clients, now, changes)
        if probes:
            self.probe_status = "unavailable" if "unavailable" in probes.values() else "ok"
        for dev_id in ids:
            dev = self.devices[dev_id]
            if dev_id in online:
                continue
            if probes.get(dev_id) == "seen":
                dev.last_seen, dev.seen_by = now, "probe"
                dev.router_misses += 1
                self.router_misses += 1
                self._set_state(dev, "home", changes)
            else:
                self._set_state(dev, "not_home", changes)
        self._finish(before, changes)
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
            "router_misses": self.router_misses,
            "devices": {
                d.id: {
                    "name": d.name, "mac": d.mac, "extra": d.extra, "state": d.state,
                    "last_seen": d.last_seen, "last_ip": d.last_ip, "seen_by": d.seen_by,
                    "router_misses": d.router_misses, "attrs": d.attrs,
                }
                for d in self.devices.values()
            },
        }

    def restore(self, saved: dict[str, Any]) -> list[str]:
        """Apply persisted state. Returns ids that were saved but are no longer wanted (to remove from HA)."""
        self.router_misses = int(saved.get("router_misses", 0))
        removed = []
        for dev_id, raw in saved.get("devices", {}).items():
            dev = self.devices.get(dev_id)
            if dev is None:
                if raw.get("extra") and self._expose_all:
                    dev = self.devices[dev_id] = Device(dev_id, raw["name"], raw["mac"], extra=True)
                else:
                    removed.append(dev_id)
                    continue
            if raw.get("mac") != dev.mac:
                continue  # that state belonged to another device
            dev.state = raw.get("state")
            dev.last_seen = raw.get("last_seen")
            dev.last_ip = raw.get("last_ip")
            dev.seen_by = raw.get("seen_by")
            dev.router_misses = int(raw.get("router_misses", 0))
            dev.attrs = {k: v for k, v in raw.get("attrs", {}).items() if k in ATTR_KEYS}
        return removed

    # -- internals ----------------------------------------------------------

    def _signatures(self) -> dict[str, tuple]:
        return {i: d.signature() for i, d in self.devices.items()}

    def _finish(self, before: dict[str, tuple], changes: Changes) -> None:
        for dev_id, dev in self.devices.items():
            if before.get(dev_id) != dev.signature():
                changes.devices.append(dev_id)

    def _set_state(self, dev: Device, state: str, changes: Changes) -> None:
        if dev.state != state:
            changes.transitions.append((dev.id, dev.state, state, dev.seen_by))
            dev.state = state

    def _ingest(self, clients: list[dict[str, Any]], now: float, changes: Changes) -> set[str]:
        """Successful router answer: source online, update devices, return ids seen online."""
        self.last_poll = now
        self.error_kind = self.error_message = self._first_failure = None
        if self.source_online is not True:
            self.source_online = True
            changes.source = "online"
        by_mac = {c["mac"]: c for c in clients}
        if self._expose_all:
            known = {d.mac for d in self.devices.values()}
            for mac, rec in by_mac.items():
                if mac not in known and is_global_mac(mac):
                    self._add_extra(mac, rec, changes)
        self.online_clients = sum(1 for c in clients if c.get("is_online"))
        online: set[str] = set()
        for dev in self.devices.values():
            rec = by_mac.get(dev.mac)
            if rec is None:
                continue
            is_online = bool(rec.get("is_online"))
            ip = rec.get("ip_addr")
            if ip and (is_online or dev.last_ip is None):
                dev.last_ip = ip
            dev.attrs.update({k: rec[k] for k in ATTR_KEYS if k in rec})
            if is_online:
                online.add(dev.id)
                dev.last_seen, dev.seen_by = now, "router"
                self._set_state(dev, "home", changes)
        return online

    def _add_extra(self, mac: str, rec: dict[str, Any], changes: Changes) -> None:
        dev_id = "mac_" + mac.replace(":", "")
        name = rec.get("hostname") or mac
        dev = self.devices[dev_id] = Device(dev_id, name, mac, extra=True)
        if not rec.get("is_online"):
            # never seen and offline: nothing to recheck, avoid probing hundreds of old clients
            self._set_state(dev, "not_home", changes)
        changes.new.append(dev_id)
