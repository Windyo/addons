# SRM Presence

Presence for Home Assistant from a Synology router (SRM). It polls the router's web API and publishes one MQTT
`device_tracker` for every client it sees online. When the router can't be read, trackers become `unavailable`, never `not_home`.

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

Every client the router reports online at least once gets a tracker, whatever its MAC (phones keep one random MAC
per network, so a locally administered MAC is not junk). Router-history records never seen online get nothing.
**Every tracker created by 0.2.0 is disabled by default**: enable the ones you need in HA (Settings, Devices &
services, Entities). **Nothing is ever deleted automatically**: delete leftovers in HA's UI.

| Entity | Meaning |
|---|---|
| `device_tracker.srm_<name>` | One per client. `source_type: router`. Attributes: mac, ip, hostname, router_name, mac_history, connection, band, mesh_node_id, is_wireless, last_seen, seen_by, router_misses. No latitude/longitude, no signal strength (it would write a state row every poll). `last_seen` is exact at every state change and is not refreshed while the device stays home. |
| `event.srm_presence_identity` | Fired when a client is matched to an existing tracker or looks like one (see below). |
| `binary_sensor.srm_presence_router` | Router readable (connectivity). |
| `sensor.srm_presence_last_poll` | Time of the last successful poll, refreshed when the status changes and at least every 5 minutes (heartbeat). |
| `sensor.srm_presence_status` | `ok`, `timeout`, `unreachable`, `http`, `auth_failed`, `permission_denied`, `api_error`, `probe_unavailable`. |
| `sensor.srm_presence_online_clients` | Clients the router lists as online. |
| `sensor.srm_presence_router_misses` | Times the router missed a device the probe found. |

The diagnostics follow the add-on's own availability only, so they stay visible while the router is blind.

### Naming

- Entity id: `device_tracker.srm_<name>`, where `<name>` is the router name in lowercase, every run of
  non-alphanumeric characters turned into one `_`, stripped, at most 40 characters. If that is empty or looks like a
  MAC, the id is `srm_<mac12>` (the MAC as 12 lowercase hex digits). If the id is already taken by another tracker,
  the last 4 hex digits of the MAC are appended (`srm_iphone_a1b2`).
- The unique id is `srm_presence_<key>`: the 12 hex digits of the first MAC, or the old id for a tracker migrated
  from 0.1.0. Both ids are fixed when the tracker is created and never change.
- Display name: the router name, or the MAC when there is none. If the router name changes the display name follows,
  unless you renamed the entity in HA (your name wins). The entity id never changes.

### Following a device by its announced name

A phone that rotates its MAC (new network, "private address" toggled) announces the same name. The add-on keeps the
existing tracker (state, history, entity id) when a new MAC appears. For a MAC online with no tracker, call it C,
with router name N, it is **followed** onto the tracker T only if all three hold:

- (a) N is not empty, does not look like a MAC, and is exactly the router name of a tracker T;
- (b) T's current MAC is not online in this poll;
- (c) no other record in the router's whole list (online and history) than C, T's current MAC and T's earlier MACs
  carries N, and no other tracker has router name N.

Then T takes the new MAC, keeps its state (no away in between) and the event `identity_followed` is published.
Otherwise:

- (a) and (c) hold but T's MAC is still online (b): C is **pending** for up to `away_after`. If T's MAC goes offline
  in that window C is followed. If the window ends, C gets its own tracker and `possible_same_device` is published
  with reason `old_mac_online`. Pending candidates are kept in memory only.
- (a) holds but (c) fails: C gets its own tracker and `possible_same_device` is published with reason `name_not_unique`.

Why so strict: names like "iPhone" repeat across households and devices, and a name is not authentication. Following
by name is a convenience to keep one tracker per phone; the three conditions make a wrong match need the exact name
and an absent old MAC.

### Event `event.srm_presence_identity`

Event types: `identity_followed`, `possible_same_device`. MQTT topic `srm_presence/identity`, QoS 1, not retained.
Payload:

```json
{"event_type": "identity_followed", "name": "Phone", "old_mac": "02:00:00:00:00:01",
 "new_mac": "02:00:00:00:00:02", "tracker": "device_tracker.srm_phone", "reason": null}
```

`old_mac` and `reason` are null when not applicable. For `possible_same_device`, `tracker` is the **new** tracker
created for C, `old_mac` is the current MAC of the existing tracker holding N (null when several trackers hold N),
and `reason` is `name_not_unique` or `old_mac_online`.

## Setup

1. **Router (SRM).** Create a dedicated account in the administrators group. Use HTTPS (default port 8001): the API
   sends the password in the query string, so plain HTTP (8000) exposes it on the LAN.
2. **Home Assistant secrets.** In `secrets.yaml` add the keys `srm_presence_username` and `srm_presence_password`,
   and `srm_presence_mqtt_username` and `srm_presence_mqtt_password` for the MQTT login (step 4).
   Credentials go in `secrets.yaml` and are referenced with `!secret` in the options. The add-on has no other
   credential input (no env file, no config file, no plain-text fallback).
3. **Add-on options** (YAML mode):

   ```yaml
   host: 192.0.2.1            # the router's LAN IP
   port: 8001
   https: true
   verify_ssl: false          # self-signed certificate
   username: "!secret srm_presence_username"
   password: "!secret srm_presence_password"
   poll_interval: 15
   away_after: 300
   blind_after: 60
   probe: true
   log_level: info
   mqtt_host: core-mosquitto
   mqtt_port: 1883
   mqtt_username: "!secret srm_presence_mqtt_username"
   mqtt_password: "!secret srm_presence_mqtt_password"
   ```

4. **MQTT.** The Mosquitto broker add-on and the MQTT integration must be installed. Add a login for the add-on in
   Mosquitto's `logins` option and put it in `mqtt_username`/`mqtt_password`. With both empty, the add-on asks the
   Supervisor for the broker and the login Mosquitto registers there; the log says which one it uses, and why the
   Supervisor refused if it did.
5. **Enable the trackers you need** in HA's entity list (all start disabled).

### Upgrading from 0.1.0

- Trackers keep their ids (`device_tracker.srm_<id>`, unique id `srm_presence_<id>`) from the saved state, and keep
  their enabled state.
- Remove the `devices` and `expose_all_clients` lines from the options. The Supervisor ignores them with a warning
  and the add-on logs that they are "no longer used"; nothing breaks if you leave them.
- Other clients on the router now appear as new, disabled trackers.

## Probes

Rechecks probe in a thread pool: at most 8 concurrent probes and at most 16 per poll. Rechecks over the budget wait for
the next poll: the device stays `home` and is never decided without its probe while `probe` is on. One fresh router
query serves the whole batch.

## Options

| Option | Default | Meaning |
|---|---|---|
| `host`, `port`, `https`, `verify_ssl` | `""`, 8001, true, false | Router address. |
| `username`, `password` | | `!secret` references. |
| `poll_interval` | 15 s | 5 to 300. |
| `away_after` | 300 s | 30 to 3600. Unseen this long triggers the recheck. |
| `blind_after` | 60 s | 15 to 600. Router unreadable this long: trackers unavailable. |
| `probe` | true | ARP/ICMP recheck. Needs the NET_RAW right and the host network. |
| `log_level` | `info` | `info` or `debug`. Credentials are never logged. |
| `mqtt_host`, `mqtt_port` | `core-mosquitto`, 1883 | Broker, used with the login below. |
| `mqtt_username`, `mqtt_password` | empty | `!secret` references to a Mosquitto login. Both empty: broker and login from the Supervisor. |

## Limits

| Limit | Value |
|---|---|
| Arrival | at most one poll (`poll_interval`) |
| Away | about `away_after` + `poll_interval` + recheck (a few seconds), and only if the recheck fails |
| Router blind | trackers `unavailable` after `blind_after`; never `not_home` |
| Request timeout | 10 s |
| Login after a failure | at most one per 5 minutes |
