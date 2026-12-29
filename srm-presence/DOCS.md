# SRM Presence

Presence for Home Assistant from a Synology router (SRM). It polls the router's web API and publishes one MQTT
`device_tracker` per configured device. When the router can't be read, trackers become `unavailable`, never `not_home`.

## How presence works

- A device the router lists as online is `home` (arrival within one poll).
- Not seen for `away_after`: **recheck**. The add-on probes the last IP the router reported (ARP, then ICMP; the
  reply's MAC must match) and sends a fresh router query. `not_home` only if **both** fail. A positive probe counts
  as a sighting (`seen_by: probe`) and restarts the window.
- Router unreadable for `blind_after`: every tracker is `unavailable` and no away decision is made. After recovery,
  a device unseen for `away_after` goes through the recheck, never straight to `not_home`.
- The add-on stops or crashes: the MQTT last will makes every entity `unavailable`. `last_seen` is kept in
  `/data/state.json` across restarts.
- Every router request has a 10 s timeout. Any error drops the session and the next poll logs in again.
- After a failed login the add-on waits 5 minutes before trying again (SRM auto-blocks IPs after repeated failures).
- `probe: false` skips the ARP/ICMP step. If the probe can't run (no permission, no route) the status says
  `probe_unavailable` and the recheck uses the fresh router query alone.

## Entities

| Entity | Meaning |
|---|---|
| `device_tracker.srm_<id>` | One per configured device. `source_type: router`, attributes: mac, ip, hostname, connection, band, mesh_node_id, is_wireless, last_seen, seen_by, router_misses. No latitude/longitude, no signal strength (it would write a state row every poll). `last_seen` is exact at every state change and is not refreshed while the device stays home. |
| `binary_sensor.srm_presence_router` | Router readable (connectivity). |
| `sensor.srm_presence_last_poll` | Time of the last successful poll, refreshed when the status changes and at least every 5 minutes (heartbeat). |
| `sensor.srm_presence_status` | `ok`, `timeout`, `unreachable`, `http`, `auth_failed`, `permission_denied`, `api_error`, `probe_unavailable`. |
| `sensor.srm_presence_online_clients` | Clients the router lists as online. |
| `sensor.srm_presence_router_misses` | Times the router missed a device the probe found. |

The diagnostics follow the add-on's own availability only, so they stay visible while the router is blind.

## Setup

1. **Router (SRM).** Create a dedicated account in the administrators group. Use HTTPS (default port 8001): the API
   sends the password in the query string, so plain HTTP (8000) exposes it on the LAN.
2. **Home Assistant secrets.** In `secrets.yaml` add the keys `srm_presence_username` and `srm_presence_password`.
   Credentials go in `secrets.yaml` and are referenced with `!secret` in the options. The add-on has no other
   credential input (no env file, no config file, no plain-text fallback).
3. **Add-on options** (YAML mode):

   ```yaml
   host: 192.168.1.1          # the router's LAN IP
   port: 8001
   https: true
   verify_ssl: false          # self-signed certificate
   username: "!secret srm_presence_username"
   password: "!secret srm_presence_password"
   poll_interval: 15
   away_after: 300
   blind_after: 60
   probe: true
   devices:
     - id: phone              # entity: device_tracker.srm_phone
       name: Phone
       mac: "AA:BB:CC:00:11:22"
     - id: laptop
       name: Laptop
       mac: "AA:BB:CC:33:44:55"
   expose_all_clients: false
   log_level: info
   ```

4. **MQTT.** The Mosquitto broker add-on and the MQTT integration must be installed; the broker settings come from the
   Supervisor.

Removing a device from the options removes its entity.

## Options

| Option | Default | Meaning |
|---|---|---|
| `host`, `port`, `https`, `verify_ssl` | `""`, 8001, true, false | Router address. |
| `username`, `password` | | `!secret` references. |
| `poll_interval` | 15 s | 5 to 300. |
| `away_after` | 300 s | 30 to 3600. Unseen this long triggers the recheck. |
| `blind_after` | 60 s | 15 to 600. Router unreadable this long: trackers unavailable. |
| `probe` | true | ARP/ICMP recheck. Needs the NET_RAW right and the host network. |
| `devices` | empty | `id` (`a-z`, `0-9`, `_`, max 40), `name`, `mac`. |
| `expose_all_clients` | false | Adds a tracker, disabled by default, for every client with a globally administered MAC. Random (locally administered) MACs are tracked only when listed. |
| `log_level` | `info` | `info` or `debug`. Credentials are never logged. |

## Limits

| Limit | Value |
|---|---|
| Arrival | at most one poll (`poll_interval`) |
| Away | about `away_after` + `poll_interval` + recheck (a few seconds), and only if the recheck fails |
| Router blind | trackers `unavailable` after `blind_after`; never `not_home` |
| Request timeout | 10 s |
| Login after a failure | at most one per 5 minutes |
