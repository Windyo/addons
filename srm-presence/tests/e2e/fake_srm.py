#!/usr/bin/env python3
"""Fake Synology SRM API plus fake Supervisor, for the end-to-end CI job. Stdlib only.

SRM_PORT (default 8000): SRM API.   CTRL_PORT (default 8099): Supervisor + /_control, /_stats.
"""
import json
import os
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

USER, PASSWORD, TOKEN = "e2e-user", "e2e-pass", "e2e-token"
MAC = "02:00:00:00:00:01"

LOCK = threading.Lock()
STATE = {"online": True, "mode": "ok", "err105_pending": False}
# None = the single default client (MAC above, toggled by {"online": ...}); a list (set by
# {"clients": [...]}) replaces it and is served as is, missing fields filled with defaults.
CLIENTS = None
STATS = {"logins": 0, "login_failures": 0, "device_calls": 0}
SIDS = set()


def device(online, mac=MAC, ip_addr="10.99.0.5", hostname="Phone", **extra):
    rec = {
        "mac": mac, "ip_addr": ip_addr, "hostname": hostname, "is_online": online,
        "is_wireless": True, "connection": "wifi", "band": "5G-1", "signal_strength": 62,
        "mesh_node_id": 0, "dev_type": "others",
    }
    rec.update(extra)
    return rec


class Base(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        print("%s %s" % (self.address_string(), fmt % args), flush=True)

    def send_json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class SrmHandler(Base):
    def do_GET(self):
        url = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        with LOCK:
            mode = STATE["mode"]
        if mode == "down":
            self.send_response(500)
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            return
        if mode == "hang":
            # A hung router never answers: sleep, then drop the connection without handling the request,
            # so a login the add-on already gave up on is not counted later.
            time.sleep(30)
            self.close_connection = True
            return
        if url.path == "/webapi/auth.cgi" and q.get("method") == "Login":
            self.login(q, mode)
        elif url.path == "/webapi/entry.cgi" and q.get("method") == "get":
            self.devices()
        else:
            self.send_json({"success": False, "error": {"code": 102}}, 404)

    def login(self, q, mode):
        good = q.get("account") == USER and q.get("passwd") == PASSWORD and mode != "bad_password"
        with LOCK:
            STATS["logins"] += 1
            if not good:
                STATS["login_failures"] += 1
                sid = None
            else:
                sid = secrets.token_hex(16)
                SIDS.add(sid)
        if good:
            self.send_json({"success": True, "data": {"sid": sid}})
        else:
            self.send_json({"success": False, "error": {"code": 400}})

    def devices(self):
        cookie = self.headers.get("Cookie", "")
        sid = next((p.strip()[3:] for p in cookie.split(";") if p.strip().startswith("id=")), "")
        with LOCK:
            STATS["device_calls"] += 1
            valid = sid in SIDS and STATE["mode"] != "bad_password"
            code = 119
            if valid and STATE["err105_pending"]:
                STATE["err105_pending"] = False
                SIDS.discard(sid)
                valid = False
                code = 105
            online = STATE["online"]
            clients = None if CLIENTS is None else [dict(c) for c in CLIENTS]
        if not valid:
            self.send_json({"success": False, "error": {"code": code}})
        else:
            self.send_json({"success": True, "data": {
                "devices": [device(online)] if clients is None else clients}})


class CtrlHandler(Base):
    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/_stats":
            with LOCK:
                self.send_json(dict(STATS))
        elif path == "/services/mqtt":
            if self.headers.get("Authorization") != "Bearer " + TOKEN:
                self.send_json({"result": "error", "message": "Unauthorized"}, 401)
                return
            # The add-on has a login in its options and must not depend on the Supervisor's MQTT service.
            self.send_json({"result": "error", "message": "Service not enabled"}, 400)
        else:
            self.send_json({"error": "not found"}, 404)

    def do_POST(self):
        global CLIENTS
        if urlparse(self.path).path != "/_control":
            self.send_json({"error": "not found"}, 404)
            return
        try:
            data = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        except ValueError:
            self.send_json({"error": "bad json"}, 400)
            return
        with LOCK:
            if "online" in data:
                STATE["online"] = bool(data["online"])
            if "clients" in data:
                lst = data["clients"]
                if not isinstance(lst, list) or not all(isinstance(c, dict) and "mac" in c for c in lst):
                    self.send_json({"error": "clients must be a list of {mac, ...}"}, 400)
                    return
                CLIENTS = [
                    device(bool(c.get("is_online", True)), **{
                        "ip_addr": "10.99.0.%d" % (10 + i), "hostname": "",
                        **{k: v for k, v in c.items() if k != "is_online"}})
                    for i, c in enumerate(lst)]
            mode = data.get("mode")
            if mode == "err105_once":
                STATE["err105_pending"] = True
            elif mode in ("ok", "down", "hang", "bad_password"):
                STATE["mode"] = mode
            elif mode is not None:
                self.send_json({"error": "unknown mode"}, 400)
                return
            snap = dict(STATE, clients=len(CLIENTS) if CLIENTS is not None else None)
        self.send_json(snap)


def serve(handler, port):
    srv = ThreadingHTTPServer(("0.0.0.0", port), handler)
    srv.daemon_threads = True
    srv.serve_forever()


if __name__ == "__main__":
    ports = (int(os.environ.get("SRM_PORT", "8000")), int(os.environ.get("CTRL_PORT", "8099")))
    threading.Thread(target=serve, args=(SrmHandler, ports[0]), daemon=True).start()
    print("fake SRM on %d, fake Supervisor/control on %d" % ports, flush=True)
    serve(CtrlHandler, ports[1])
