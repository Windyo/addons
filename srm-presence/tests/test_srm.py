import pytest
from srm_stub import FakeSrm, err, ok

from srm_presence.srm import SrmClient, SrmError


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def client(server, clock=None, timeout=2.0):
    return SrmClient("127.0.0.1", server.port, False, False, "user", "p@ss w/rd", timeout, clock or Clock())


def sequence(*answers):
    items = list(answers)
    return lambda: items.pop(0) if len(items) > 1 else items[0]


def test_login_and_devices_requests_match_library():
    with FakeSrm() as srv:
        srv.devices = lambda: ok({"devices": [{"mac": "AA:BB:CC:00:11:22", "is_online": True}]})
        result = client(srv).get_devices()
    assert result == [{"mac": "aa:bb:cc:00:11:22", "is_online": True}]
    path, query, cookie = srv.logins()[0]
    assert path == "/webapi/auth.cgi"
    assert query == {"api": "SYNO.API.Auth", "version": "2", "method": "Login",
                     "account": "user", "passwd": "p@ss w/rd", "format": "sid"}
    assert cookie is None
    path, query, cookie = srv.queries()[0]
    assert path == "/webapi/entry.cgi"
    assert query == {"api": "SYNO.Core.Network.NSM.Device", "method": "get", "version": "1"}
    assert cookie == "id=SID1"


def test_session_is_reused():
    with FakeSrm() as srv:
        c = client(srv)
        c.get_devices()
        c.get_devices()
    assert len(srv.logins()) == 1 and len(srv.queries()) == 2


@pytest.mark.parametrize("code", [106, 107, 119])
def test_session_expired_relogs_once_and_retries(code):
    with FakeSrm() as srv:
        srv.devices = sequence(err(code), ok({"devices": []}))
        srv.login = sequence(ok({"sid": "A"}), ok({"sid": "B"}))
        assert client(srv).get_devices() == []
    assert len(srv.logins()) == 2
    assert [q[2] for q in srv.queries()] == ["id=A", "id=B"]


def test_105_relogin_then_ok():
    with FakeSrm() as srv:
        srv.devices = sequence(err(105), ok({"devices": []}))
        assert client(srv).get_devices() == []
    assert len(srv.logins()) == 2


def test_105_twice_is_permission_denied():
    with FakeSrm() as srv:
        srv.devices = lambda: err(105)
        with pytest.raises(SrmError) as exc:
            client(srv).get_devices()
    assert exc.value.kind == "permission_denied"
    assert len(srv.logins()) == 2 and len(srv.queries()) == 2
    assert "permission" in str(exc.value) and "no new login before" in str(exc.value)


def test_permission_denied_blocks_logins_for_300_seconds():
    clock = Clock()
    with FakeSrm() as srv:
        srv.devices = lambda: err(105)
        c = client(srv, clock)
        with pytest.raises(SrmError):
            c.get_devices()
        requests = len(srv.requests)
        clock.now += 299
        with pytest.raises(SrmError) as again:
            c.get_devices()
        assert again.value.kind == "permission_denied" and len(srv.requests) == requests
        clock.now += 2
        with pytest.raises(SrmError):
            c.get_devices()
        assert len(srv.logins()) == 4  # 2 before the block, 2 after


def test_wrong_password_blocks_logins_for_300_seconds():
    clock = Clock()
    with FakeSrm() as srv:
        srv.login = lambda: err(402)
        c = client(srv, clock)
        with pytest.raises(SrmError) as first:
            c.get_devices()
        assert first.value.kind == "auth_failed"
        assert "402" in str(first.value)
        clock.now += 299
        with pytest.raises(SrmError) as second:
            c.get_devices()
        assert second.value.kind == "auth_failed" and "no new login before" in str(second.value)
        assert len(srv.requests) == 1
        clock.now += 2
        with pytest.raises(SrmError):
            c.get_devices()
        assert len(srv.logins()) == 2
    assert "p@ss" not in str(first.value)


def test_other_codes_are_api_errors_and_drop_session():
    with FakeSrm() as srv:
        srv.devices = sequence(err(999), ok({"devices": []}))
        c = client(srv)
        with pytest.raises(SrmError) as exc:
            c.get_devices()
        assert exc.value.kind == "api_error" and "999" in str(exc.value)
        c.get_devices()
    assert len(srv.logins()) == 2


def test_timeout():
    with FakeSrm() as srv:
        srv.sleep = 0.6
        with pytest.raises(SrmError) as exc:
            client(srv, timeout=0.2).get_devices()
    assert exc.value.kind == "timeout"


def test_connection_refused_is_unreachable():
    with FakeSrm() as srv:
        port = srv.port
    c = SrmClient("127.0.0.1", port, False, False, "a", "b", 1.0, Clock())
    with pytest.raises(SrmError) as exc:
        c.get_devices()
    assert exc.value.kind == "unreachable"


@pytest.mark.parametrize("body", [b"<html>nope</html>", b"[1,2]", b'{"foo": 1}'])
def test_garbage_is_http_error(body):
    with FakeSrm() as srv:
        srv.login = lambda: body
        with pytest.raises(SrmError) as exc:
            client(srv).get_devices()
    assert exc.value.kind == "http"


def test_missing_device_list_is_http_error():
    with FakeSrm() as srv:
        srv.devices = lambda: ok({"nodes": []})
        with pytest.raises(SrmError) as exc:
            client(srv).get_devices()
    assert exc.value.kind == "http"
