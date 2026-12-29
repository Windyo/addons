import json
import logging

import pytest

from srm_presence.config import ConfigError, load, parse

BASE = {
    "host": "192.0.2.1", "port": 8001, "https": True, "verify_ssl": False, "username": "u", "password": "p",
    "poll_interval": 15, "away_after": 300, "blind_after": 60, "probe": True,
    "log_level": "info",
}


def with_(**changes):
    return {**BASE, **changes}


def test_valid_options():
    opts = parse(BASE)
    assert opts.poll_interval == 15 and opts.https is True
    assert not hasattr(opts, "devices") and not hasattr(opts, "expose_all_clients")


def test_leftover_options_are_logged_once_and_ignored(caplog):
    caplog.set_level(logging.INFO, logger="srm_presence")
    opts = parse(with_(devices=[{"id": "x", "name": "n", "mac": "bad"}], expose_all_clients=True))
    assert opts.host == "192.0.2.1"
    lines = [r.getMessage() for r in caplog.records]
    assert lines == [
        "option 'devices' is no longer used; remove it from the add-on options",
        "option 'expose_all_clients' is no longer used; remove it from the add-on options",
    ]


@pytest.mark.parametrize("changes", [
    {"host": " "}, {"host": 5}, {"port": 0}, {"port": True}, {"https": "yes"},
    {"poll_interval": 4}, {"poll_interval": 301}, {"away_after": 29}, {"blind_after": 14},
    {"poll_interval": 60, "blind_after": 60}, {"blind_after": 300, "away_after": 300},
    {"log_level": "trace"}, {"probe": 1},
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
