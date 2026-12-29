from srm_presence.logic import Presence, is_global_mac

S22 = "02:00:00:00:00:08"
AORUS = "00:11:22:33:44:55"


def rec(mac, online=True, ip="192.0.2.56", **extra):
    return {"mac": mac, "is_online": online, "ip_addr": ip, "hostname": "h", **extra}


def make(expose_all=False, probe=True):
    return Presence([("s22", "S22", S22), ("aorus", "Aorus", AORUS)], 300, 60, probe, expose_all)


def test_arrival_sets_home_and_attributes():
    p = make()
    ch = p.on_poll_ok([rec(S22, band="5G", is_wireless=True)], 1000)
    d = p.devices["s22"]
    assert (d.state, d.last_seen, d.last_ip, d.seen_by) == ("home", 1000, "192.0.2.56", "router")
    assert d.attrs["band"] == "5G" and d.attrs["is_wireless"] is True
    assert ch.source == "online" and "s22" in ch.devices
    assert ch.transitions == [("s22", None, "home", "router")]


def test_home_to_not_home_only_after_away_after_and_negative_recheck():
    p = make()
    p.on_poll_ok([rec(S22), rec(AORUS)], 1000)
    ch = p.on_poll_ok([rec(S22, False), rec(AORUS)], 1299)
    assert ch.recheck == [] and p.devices["s22"].state == "home"
    ch = p.on_poll_ok([rec(S22, False), rec(AORUS)], 1300)
    assert ch.recheck == ["s22"] and p.devices["s22"].state == "home"
    ch = p.on_recheck(["s22"], {"s22": "not_seen"}, [rec(S22, False), rec(AORUS)], 1301)
    assert p.devices["s22"].state == "not_home"
    assert ch.transitions == [("s22", "home", "not_home", "router")]
    assert p.on_poll_ok([rec(S22, False), rec(AORUS)], 1316).recheck == []


def test_positive_probe_keeps_home_and_restarts_window():
    p = make()
    p.on_poll_ok([rec(S22)], 1000)
    p.on_poll_ok([rec(S22, False)], 1300)
    p.on_recheck(["s22"], {"s22": "seen"}, [rec(S22, False)], 1302)
    d = p.devices["s22"]
    assert (d.state, d.last_seen, d.seen_by, d.router_misses) == ("home", 1302, "probe", 1)
    assert p.router_misses == 1
    assert "s22" not in p.on_poll_ok([rec(S22, False)], 1601).recheck
    assert "s22" in p.on_poll_ok([rec(S22, False)], 1602).recheck


def test_fresh_query_online_wins_over_probe():
    p = make()
    p.on_poll_ok([rec(S22)], 1000)
    p.on_poll_ok([rec(S22, False)], 1300)
    p.on_recheck(["s22"], {"s22": "not_seen"}, [rec(S22, True)], 1301)
    d = p.devices["s22"]
    assert (d.state, d.seen_by, d.router_misses) == ("home", "router", 0)


def test_probe_unavailable_falls_back_to_fresh_query_and_reports_status():
    p = make()
    p.on_poll_ok([rec(S22)], 1000)
    p.on_poll_ok([rec(S22, False)], 1300)
    p.on_recheck(["s22"], {"s22": "unavailable"}, [rec(S22, False)], 1301)
    assert p.devices["s22"].state == "not_home"
    assert p.status() == "probe_unavailable" and p.diag()["probe"] == "unavailable"


def test_probe_disabled_status_stays_ok():
    p = make(probe=False)
    p.on_poll_ok([rec(S22)], 1000)
    p.on_poll_ok([rec(S22, False)], 1300)
    p.on_recheck(["s22"], {}, [rec(S22, False)], 1301)
    assert p.devices["s22"].state == "not_home"
    assert p.status() == "ok" and p.diag()["probe"] == "off"


def test_never_seen_device_goes_to_recheck_then_not_home():
    p = make()
    ch = p.on_poll_ok([], 1000)
    assert ch.recheck == ["s22", "aorus"]
    p.on_recheck(ch.recheck, {}, [], 1001)
    assert p.devices["s22"].state == "not_home" and p.devices["aorus"].state == "not_home"


def test_blind_for_ten_minutes_never_decides_away():
    p = make()
    p.on_poll_ok([rec(S22)], 1000)
    sources = []
    for i in range(1, 21):
        ch = p.on_poll_failed("timeout", "no answer", 1000 + i * 30)
        if ch.source:
            sources.append((1000 + i * 30, ch.source))
    d = p.devices["s22"]
    assert sources == [(1090, "offline")]  # first failure 1030 + blind_after 60
    assert (d.state, d.last_seen) == ("home", 1000)
    assert p.status() == "timeout" and p.source_online is False


def test_recovery_after_long_blind_rechecks_instead_of_not_home():
    p = make()
    p.on_poll_ok([rec(S22)], 1000)
    for i in range(1, 21):
        p.on_poll_failed("unreachable", "x", 1000 + i * 30)
    ch = p.on_poll_ok([rec(S22, False)], 1700)
    assert ch.source == "online" and "s22" in ch.recheck
    assert p.devices["s22"].state == "home" and p.status() == "ok"


def test_short_failure_does_not_go_blind():
    p = make()
    p.on_poll_ok([rec(S22)], 1000)
    assert p.on_poll_failed("timeout", "x", 1010).source is None
    assert p.on_poll_failed("timeout", "x", 1060).source is None
    p.on_poll_ok([rec(S22)], 1070)
    assert p.on_poll_failed("timeout", "x", 1100).source is None
    assert p.on_poll_failed("timeout", "x", 1159).source is None
    assert p.on_poll_failed("timeout", "x", 1160).source == "offline"


def test_persist_and_restore():
    p = make()
    p.on_poll_ok([rec(S22, band="5G")], 1000)
    p.on_poll_ok([rec(S22, False)], 1300)
    p.on_recheck(["s22"], {"s22": "seen"}, [rec(S22, False)], 1302)
    saved = p.to_dict()
    q = make()
    assert q.restore(saved) == []
    d = q.devices["s22"]
    assert (d.state, d.last_seen, d.last_ip, d.router_misses, d.attrs["band"]) == ("home", 1302, "192.0.2.56", 1, "5G")
    assert q.router_misses == 1
    assert q.on_poll_ok([rec(S22, False)], 1400).recheck == ["aorus"]


def test_restore_reports_removed_devices():
    p = make()
    p.on_poll_ok([rec(S22)], 1000)
    saved = p.to_dict()
    q = Presence([("s22", "S22", S22)], 300, 60, True, False)
    assert q.restore(saved) == ["aorus"]


def test_is_global_mac():
    assert not is_global_mac(S22)  # fe: locally administered
    assert not is_global_mac("06:00:00:00:00:02")
    assert is_global_mac(AORUS)


def test_expose_all_filters_random_macs_and_follows_rules():
    p = make(expose_all=True)
    clients = [
        rec(S22), rec(AORUS), rec("06:00:00:00:00:02"),
        rec("a8:5e:45:00:00:01", hostname="tv"), rec("a8:5e:45:00:00:02", online=False),
    ]
    ch = p.on_poll_ok(clients, 1000)
    assert sorted(ch.new) == ["mac_a85e45000001", "mac_a85e45000002"]
    assert p.devices["mac_a85e45000001"].state == "home" and p.devices["mac_a85e45000001"].extra
    assert p.devices["mac_a85e45000001"].name == "tv"
    assert p.devices["mac_a85e45000002"].state == "not_home"
    assert "mac_726c1b708e1b" not in p.devices
    # an extra that goes quiet is rechecked like any other
    ch = p.on_poll_ok(clients[:3] + [rec("a8:5e:45:00:00:01", online=False)], 1300)
    assert ch.recheck == ["mac_a85e45000001"]


def test_expose_all_extras_are_restored_only_when_enabled():
    p = make(expose_all=True)
    p.on_poll_ok([rec("a8:5e:45:00:00:01")], 1000)
    saved = p.to_dict()
    on = make(expose_all=True)
    assert on.restore(saved) == [] and "mac_a85e45000001" in on.devices
    off = make(expose_all=False)
    assert off.restore(saved) == ["mac_a85e45000001"]


def test_restore_ignores_state_saved_for_another_mac():
    p = make()
    p.on_poll_ok([rec(S22)], 1000)
    saved = p.to_dict()
    q = Presence([("s22", "S22", "aa:bb:cc:00:00:01"), ("aorus", "Aorus", AORUS)], 300, 60, True, False)
    assert q.restore(saved) == []
    assert q.devices["s22"].state is None and q.devices["s22"].last_seen is None


def test_signal_strength_is_not_tracked():
    p = make()
    p.on_poll_ok([rec(S22, signal_strength=70)], 1000)
    ch = p.on_poll_ok([rec(S22, signal_strength=55)], 1015)
    assert ch.devices == [] and "signal_strength" not in p.devices["s22"].attrs
