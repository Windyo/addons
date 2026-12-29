"""Synology SRM web API client (same calls as the synology-srm 0.2 library, plus timeouts and re-login)."""
import json
import socket
import ssl
import time
from datetime import datetime, timedelta, timezone
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import Any

AUTH_BLOCK_SECONDS = 300
SESSION_ERRORS = (105, 106, 107, 119)
LOGIN_AUTH_CODES = (400, 401, 402, 403, 404)


class SrmError(Exception):
    """kind: timeout | unreachable | http | auth_failed | permission_denied | api_error."""

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind


class SrmClient:
    def __init__(
        self,
        host: str,
        port: int,
        https: bool,
        verify_ssl: bool,
        username: str,
        password: str,
        timeout: float = 10.0,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._base = f"{'https' if https else 'http'}://{host}:{port}/webapi"
        self._username = username
        self._password = password
        self._timeout = timeout
        self._clock = clock
        self._sid: str | None = None
        self._blocked_until = 0.0
        self._block_kind = "auth_failed"
        self._block_message = ""
        self._context: ssl.SSLContext | None = None
        if https:
            self._context = ssl.create_default_context()
            if not verify_ssl:
                self._context.check_hostname = False
                self._context.verify_mode = ssl.CERT_NONE

    def _get(self, path: str, params: dict[str, str], cookie: str | None = None) -> dict[str, Any]:
        url = f"{self._base}/{path}?{urllib.parse.urlencode(params)}"
        request = urllib.request.Request(url)
        if cookie:
            request.add_header("Cookie", f"id={cookie}")
        try:
            with urllib.request.urlopen(request, timeout=self._timeout, context=self._context) as resp:
                body = resp.read()
        except urllib.error.HTTPError as err:
            raise SrmError("http", f"HTTP status {err.code}") from None
        except TimeoutError:
            raise SrmError("timeout", f"no answer within {self._timeout:g} s") from None
        except urllib.error.URLError as err:
            if isinstance(err.reason, (TimeoutError, socket.timeout)):
                raise SrmError("timeout", f"no answer within {self._timeout:g} s") from None
            raise SrmError("unreachable", f"router unreachable: {type(err.reason).__name__}") from None
        except OSError as err:
            raise SrmError("unreachable", f"router unreachable: {type(err).__name__}") from None
        except Exception as err:  # http.client protocol errors
            raise SrmError("http", f"bad response: {type(err).__name__}") from None
        try:
            data = json.loads(body)
        except ValueError:
            raise SrmError("http", "response is not JSON") from None
        if not isinstance(data, dict) or "success" not in data:
            raise SrmError("http", "unexpected response shape")
        return data

    @staticmethod
    def _code(data: dict[str, Any]) -> int:
        error = data.get("error")
        code = error.get("code") if isinstance(error, dict) else None
        return code if isinstance(code, int) else -1

    def _login(self) -> None:
        now = self._clock()
        if now < self._blocked_until:
            raise SrmError(self._block_kind, self._block_message)
        params = {
            "api": "SYNO.API.Auth",
            "version": "2",
            "method": "Login",
            "account": self._username,
            "passwd": self._password,
            "format": "sid",
        }
        data = self._get("auth.cgi", params)
        sid = data.get("data", {}).get("sid") if isinstance(data.get("data"), dict) else None
        if data.get("success") is not True or not sid:
            self._block("auth_failed", f"login refused (code {self._code(data)})")
        self._sid = sid

    def _block(self, kind: str, reason: str) -> None:
        """Refuse logins for AUTH_BLOCK_SECONDS (SRM blocks IPs after repeated failures). The message is stable."""
        self._blocked_until = self._clock() + AUTH_BLOCK_SECONDS
        retry = datetime.now(timezone.utc) + timedelta(seconds=AUTH_BLOCK_SECONDS)
        self._block_kind = kind
        self._block_message = f"{reason}, no new login before {retry:%H:%M:%S} UTC"
        raise SrmError(kind, self._block_message)

    def _query(self) -> dict[str, Any]:
        params = {"api": "SYNO.Core.Network.NSM.Device", "method": "get", "version": "1"}
        return self._get("entry.cgi", params, cookie=self._sid)

    def get_devices(self) -> list[dict[str, Any]]:
        """Return the router's client list (mac lowercased). Raises SrmError; any error drops the session."""
        try:
            return self._get_devices()
        except SrmError:
            self._sid = None
            raise

    def _get_devices(self) -> list[dict[str, Any]]:
        if self._sid is None:
            self._login()
        data = self._query()
        if data.get("success") is not True and self._code(data) in SESSION_ERRORS:
            self._sid = None
            self._login()
            data = self._query()
            if data.get("success") is not True and self._code(data) == 105:
                self._block("permission_denied", "account lacks permission (code 105)")
        if data.get("success") is not True:
            raise SrmError("api_error", f"router error code {self._code(data)}")
        payload = data.get("data")
        devices = payload.get("devices") if isinstance(payload, dict) else None
        if not isinstance(devices, list):
            raise SrmError("http", "device list missing in response")
        result = []
        for item in devices:
            if isinstance(item, dict) and isinstance(item.get("mac"), str):
                result.append({**item, "mac": item["mac"].lower()})
        return result
