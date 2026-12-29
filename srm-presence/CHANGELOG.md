# Changelog

## 0.1.0

- First release. Polls the Synology SRM web API (`SYNO.Core.Network.NSM.Device`) and publishes MQTT device
  trackers (`device_tracker.srm_<id>`) with discovery.
- Away only after `away_after` without a sighting **and** a failed recheck (ARP/ICMP probe of the last IP,
  then a fresh router query).
- Router unreadable for `blind_after`: every tracker is `unavailable`, never `not_home`.
- Request timeout 10 s; any error drops the session; no login for 5 min after a failed login (SRM auto-block).
- Diagnostics: router connectivity, last poll, status, online clients, router misses.
