# Changelog

## 0.2.1

- MQTT login options `mqtt_host` (default `core-mosquitto`), `mqtt_port` (1883), `mqtt_username` and `mqtt_password`
  (`!secret` references, masked). With both login options empty the add-on still asks the Supervisor; the service is
  now `mqtt:want` instead of `mqtt:need`.
- A refused or failed broker connection is logged (it was silent), and so is the first successful one.
- The MQTT service request logs the Supervisor's HTTP status and message (it only said `HTTPError`), and
  a missing `SUPERVISOR_TOKEN` is logged once at start.

## 0.2.0

- Every client the router reports online gets a tracker (any MAC type), disabled by default. The `devices` and
  `expose_all_clients` options are gone (ignored with an info line if left in the saved options). Nothing is deleted
  automatically.
- Entity ids `device_tracker.srm_<router name>` (`srm_<mac12>` for unnamed clients, last 4 hex digits appended on a
  clash), fixed at creation. 0.1.0 trackers keep their ids and registry entries.
- A device that changes MAC but announces the same unique name is followed onto its tracker (three conditions, a
  pending window of `away_after`). New event entity `event.srm_presence_identity` (`identity_followed`,
  `possible_same_device`), not retained.
- Rechecks scale: at most 8 concurrent probes, at most 16 per poll, the rest deferred to the next poll.
- State file version 2; a 0.1.0 state file is migrated.

## 0.1.0

- First release. Polls the Synology SRM web API (`SYNO.Core.Network.NSM.Device`) and publishes MQTT device
  trackers (`device_tracker.srm_<id>`) with discovery.
- Away only after `away_after` without a sighting **and** a failed recheck (ARP/ICMP probe of the last IP,
  then a fresh router query).
- Router unreadable for `blind_after`: every tracker is `unavailable`, never `not_home`.
- Request timeout 10 s; any error drops the session; no login for 5 min after a failed login (SRM auto-block).
- Diagnostics: router connectivity, last poll, status, online clients, router misses.
