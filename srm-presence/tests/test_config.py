import json

import pytest

from srm_presence.config import ConfigError, load, parse

BASE = {
    "host": "192.0.2.1", "port": 8001, "https": True, "verify_ssl": False, "username": "u", "password": "p",
    "poll_interval": 15, "away_after": 300, "blind_after": 60, "probe": True,
    "devices": [{"id": "s22", "name": "S22", "mac": "02:00:00:00:00:08"}],
    "expose_all_clients": False, "log_level": "info",
}


def with_(**changes):
    return {**BASE, **changes}


def test_valid_options_normalise_mac():
    opts = parse(BASE)
    assert opts.devices[0].mac == "02:00:00:00:00:08"
    assert opts.poll_interval == 15 and opts.https is True


def test_devices_default_to_empty():
    raw = dict(BASE)
    del raw["devices"]
    assert parse(raw).devices == ()


@pytest.mark.parametrize("changes", [
    {"host": " "}, {"host": 5}, {"port": 0}, {"port": True}, {"https": "yes"},
    {"poll_interval": 4}, {"poll_interval": 301}, {"away_after": 29}, {"blind_after": 14},
    {"poll_interval": 60, "blind_after": 60}, {"blind_after": 300, "away_after": 300},
    {"log_level": "trace"}, {"probe": 1}, {"expose_all_clients": None},
    {"devices": "x"}, {"devices": [{"id": "Bad Id", "name": "n", "mac": "02:00:00:00:00:08"}]},
    {"devices": [{"id": "a", "name": "n", "mac": "02:00:00:00:00"}]},
    {"devices": [{"id": "a", "name": "n", "mac": "02:00:00:00:00:08"},
                 {"id": "a", "name": "m", "mac": "02:00:00:00:00:09"}]},
    {"devices": [{"id": "a", "name": "n", "mac": "02:00:00:00:00:08"},
                 {"id": "b", "name": "m", "mac": "02:00:00:00:00:08"}]},
])
def test_invalid_options(changes):
    with pytest.raises(ConfigError):
        parse(with_(**changes))


def test_missing_option_and_non_object():
    raw = dict(BASE)
    del raw["host"]
    with pytest.raises(ConfigError):
        parse(raw)
    with pytest.raises(ConfigError):
        parse([])


def test_load_errors_do_not_echo_content(tmp_path):
    bad = tmp_path / "o.json"
    bad.write_text('{"password": "secret-value"')
    with pytest.raises(ConfigError) as exc:
        load(str(bad))
    assert "secret-value" not in str(exc.value)
    good = tmp_path / "g.json"
    good.write_text(json.dumps(BASE))
    assert load(str(good)).host == "192.0.2.1"
    with pytest.raises(ConfigError):
        load(str(tmp_path / "missing.json"))


@pytest.mark.parametrize("key", ["username", "password"])
def test_empty_credentials_point_at_secret(key):
    with pytest.raises(ConfigError, match=f"!secret srm_presence_{key}"):
        parse(with_(**{key: ""}))
