"""Local HTTP server that behaves like the SRM web API, with scripted answers."""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse


def ok(data):
    return {"success": True, "data": data}


def err(code):
    return {"success": False, "error": {"code": code}}


class FakeSrm:
    """`login` and `devices` are callables returning a JSON-able object, raw bytes, or ("sleep", seconds)."""

    def __init__(self):
        self.requests = []  # (path, query dict, cookie)
        self.login = lambda: ok({"sid": "SID1"})
        self.devices = lambda: ok({"devices": []})
        self.sleep = 0.0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                url = urlparse(self.path)
                query = {k: v[0] for k, v in parse_qs(url.query).items()}
                outer.requests.append((url.path, query, self.headers.get("Cookie")))
                if outer.sleep:
                    time.sleep(outer.sleep)
                answer = outer.login() if url.path.endswith("auth.cgi") else outer.devices()
                body = answer if isinstance(answer, bytes) else json.dumps(answer).encode()
                try:
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except OSError:
                    pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._server.shutdown()
        self._server.server_close()

    def logins(self):
        return [r for r in self.requests if r[0].endswith("auth.cgi")]

    def queries(self):
        return [r for r in self.requests if r[0].endswith("entry.cgi")]
