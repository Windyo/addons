import logging

import pytest

from srm_presence.logic import Presence, mac_like, slug

PHONE = "02:00:00:00:00:08"
PHONE2 = "02:00:00:00:00:09"
PHONE3 = "02:00:00:00:00:0a"
PC = "00:11:22:33:44:55"
K_PHONE, K_PC = "020000000008", "001122334455"


def rec(mac, online=True, ip="192.0.2.56", name="Phone", **extra):
    return {"mac": mac, "is_online": online, "ip_addr": ip, "hostname": name, **extra}


def make(probe=True):
    return Presence(300, 60, probe)


def seeded(probe=True):
    """Two trackers created from a first poll: Phone and PC."""
    p = make(probe)
    p.on_poll_ok([rec(PHONE), rec(PC, name="PC", ip="192.0.2.57")], 1000)
    return p


def test_arrival_creates_tracker_home_with_attributes():
    p = make()
    ch = p.on_poll_ok([rec(PHONE, band="5G", is_wireless=True)], 1000)
    t = p.trackers[K_PHONE]
    assert (t.state, t.last_seen, t.last_ip, t.seen_by) == ("home", 1000, "192.0.2.56", "router")
    assert t.attrs["band"] == "5G" and t.attrs["is_wireless"] is True
    assert (t.object_id, t.unique_id, t.router_name, t.migrated) == ("srm_phone", "srm_presence_020000000008", "Phone", False)
    assert ch.source == "online" and ch.new == [K_PHONE] and K_PHONE in ch.devices
    assert ch.transitions == [(K_PHONE, None, "home", "router")]


def test_history_only_records_get_no_tracker():
    p = make()
    ch = p.on_poll_ok([rec(PHONE, online=False), rec(PC)], 1000)
    assert list(p.trackers) == [K_PC] and ch.new == [K_PC]
    assert p.on_poll_ok([rec(PHONE, online=False), rec(PC)], 1015).new == []


def test_home_to_not_home_only_after_away_after_and_negative_recheck():
    p = seeded()
    ch = p.on_poll_ok([rec(PHONE, False), rec(PC, name="PC")], 1299)
    assert ch.recheck == [] and p.trackers[K_PHONE].state == "home"
    ch = p.on_poll_ok([rec(PHONE, False), rec(PC, name="PC")], 1300)
    assert ch.recheck == [K_PHONE] and p.trackers[K_PHONE].state == "home"
    ch = p.on_recheck([K_PHONE], {K_PHONE: "not_seen"}, [rec(PHONE, False), rec(PC, name="PC")], 1301)
    assert p.trackers[K_PHONE].state == "not_home"
    assert ch.transitions == [(K_PHONE, "home", "not_home", "router")]
    assert p.on_poll_ok([rec(PHONE, False), rec(PC, name="PC")], 1316).recheck == []


def test_positive_probe_keeps_home_and_restarts_window():
    p = seeded()
    p.on_poll_ok([rec(PHONE, False)], 1300)
    p.on_recheck([K_PHONE], {K_PHONE: "seen"}, [rec(PHONE, False)], 1302)
    t = p.trackers[K_PHONE]
    assert (t.state, t.last_seen, t.seen_by, t.router_misses) == ("home", 1302, "probe", 1)
    assert p.router_misses == 1
    assert K_PHONE not in p.on_poll_ok([rec(PHONE, False)], 1601).recheck
    assert K_PHONE in p.on_poll_ok([rec(PHONE, False)], 1602).recheck


def test_fresh_query_online_wins_over_probe():
    p = seeded()
    p.on_poll_ok([rec(PHONE, False)], 1300)
    p.on_recheck([K_PHONE], {K_PHONE: "not_seen"}, [rec(PHONE, True)], 1301)
    t = p.trackers[K_PHONE]
    assert (t.state, t.seen_by, t.router_misses) == ("home", "router", 0)


def test_probe_unavailable_falls_back_to_fresh_query_and_reports_status():
    p = seeded()
    p.on_poll_ok([rec(PHONE, False)], 1300)
    p.on_recheck([K_PHONE], {K_PHONE: "unavailable"}, [rec(PHONE, False)], 1301)
    assert p.trackers[K_PHONE].state == "not_home"
    assert p.status() == "probe_unavailable" and p.diag()["probe"] == "unavailable"


def test_probe_disabled_status_stays_ok():
    p = seeded(probe=False)
    p.on_poll_ok([rec(PHONE, False)], 1300)
    p.on_recheck([K_PHONE], {}, [rec(PHONE, False)], 1301)
    assert p.trackers[K_PHONE].state == "not_home"
    assert p.status() == "ok" and p.diag()["probe"] == "off"


def test_deferred_recheck_stays_home_and_is_decided_next_poll():
    p = seeded()
    gone = [rec(PHONE, False), rec(PC, False, name="PC")]
    ch = p.on_poll_ok(gone, 1300)
    assert ch.recheck == [K_PHONE, K_PC]
    p.on_recheck(ch.recheck, {K_PHONE: "not_seen"}, gone, 1301, deferred={K_PC})
    assert p.trackers[K_PHONE].state == "not_home" and p.trackers[K_PC].state == "home"
    ch = p.on_poll_ok(gone, 1316)
    assert ch.recheck == [K_PC]
    p.on_recheck(ch.recheck, {K_PC: "not_seen"}, gone, 1317)
    assert p.trackers[K_PC].state == "not_home"


def test_blind_for_ten_minutes_never_decides_away():
    p = seeded()
    sources = []
    for i in range(1, 21):
        ch = p.on_poll_failed("timeout", "no answer", 1000 + i * 30)
        if ch.source:
            sources.append((1000 + i * 30, ch.source))
    t = p.trackers[K_PHONE]
    assert sources == [(1090, "offline")]  # first failure 1030 + blind_after 60
    assert (t.state, t.last_seen) == ("home", 1000)
    assert p.status() == "timeout" and p.source_online is False


def test_recovery_after_long_blind_rechecks_instead_of_not_home():
    p = seeded()
    for i in range(1, 21):
        p.on_poll_failed("unreachable", "x", 1000 + i * 30)
    ch = p.on_poll_ok([rec(PHONE, False)], 1700)
    assert ch.source == "online" and K_PHONE in ch.recheck
    assert p.trackers[K_PHONE].state == "home" and p.status() == "ok"


def test_short_failure_does_not_go_blind():
    p = seeded()
    assert p.on_poll_failed("timeout", "x", 1010).source is None
    assert p.on_poll_failed("timeout", "x", 1060).source is None
    p.on_poll_ok([rec(PHONE)], 1070)
    assert p.on_poll_failed("timeout", "x", 1100).source is None
    assert p.on_poll_failed("timeout", "x", 1159).source is None
    assert p.on_poll_failed("timeout", "x", 1160).source == "offline"


def test_signal_strength_is_not_tracked():
    p = make()
    p.on_poll_ok([rec(PHONE, signal_strength=70)], 1000)
    ch = p.on_poll_ok([rec(PHONE, signal_strength=55)], 1015)
    assert ch.devices == [] and "signal_strength" not in p.trackers[K_PHONE].attrs


# -- creation, object ids -------------------------------------------------


def test_slug_and_mac_like():
    assert slug("Galaxy-S21-5G") == "galaxy_s21_5g"
    assert slug("  --Ünï cödé!! ") == "n_c_d"
    assert slug("x" * 60) == "x" * 40
    assert slug("é") == ""
    for name in ("02:00:00:00:00:08", "02-00-00-00-00-08", "0200.0000.0008", "020000000008", "AA:BB:CC:DD:EE:FF"):
        assert mac_like(name)
    for name in ("Phone", "02:00:00:00:00", "02:00:00:00:00:0g", "0200000000080"):
        assert not mac_like(name)


def test_object_id_slug_and_collision_suffix():
    p = make()
    p.on_poll_ok([rec(PHONE, name="Galaxy-S21-5G"), rec(PHONE2, name="Galaxy S21 5G")], 1000)
    assert p.trackers[K_PHONE].object_id == "srm_galaxy_s21_5g"
    assert p.trackers["020000000009"].object_id == "srm_galaxy_s21_5g_0009"


@pytest.mark.parametrize("name", ["", "   ", None, "02:00:00:00:00:08", "02-00-00-00-00-08", "é!"])
def test_mac_like_or_empty_names_fall_back_to_mac(name):
    p = make()
    p.on_poll_ok([rec(PHONE, name=name)], 1000)
    t = p.trackers[K_PHONE]
    assert t.object_id == "srm_020000000008"
    assert t.router_name == (name.strip() or None if isinstance(name, str) else None)


def test_router_rename_updates_name_but_not_ids():
    p = seeded()
    ch = p.on_poll_ok([rec(PHONE, name="My Phone"), rec(PC, name="PC")], 1015)
    t = p.trackers[K_PHONE]
    assert t.router_name == "My Phone" and t.object_id == "srm_phone" and t.unique_id == "srm_presence_020000000008"
    assert ch.renamed == [K_PHONE]
    assert p.on_poll_ok([rec(PHONE, name="My Phone")], 1030).renamed == []
    # an empty hostname does not wipe the name
    p.on_poll_ok([rec(PHONE, name="")], 1045)
    assert t.router_name == "My Phone"


def test_name_less_tracker_is_renamed_when_its_mac_changes_or_name_appears():
    p = make()
    p.on_poll_ok([rec(PHONE, name="")], 1000)
    assert p.trackers[K_PHONE].display_name == PHONE
    assert p.on_poll_ok([rec(PHONE, name="Phone")], 1015).renamed == [K_PHONE]


# -- follow by announced name ---------------------------------------------


def test_follow_happy_path_no_away_period():
    p = seeded()
    t = p.trackers[K_PHONE]
    ch = p.on_poll_ok([rec(PHONE, False), rec(PHONE2, ip="192.0.2.99"), rec(PC, name="PC")], 1015)
    assert list(p.trackers) == [K_PHONE, K_PC] and ch.new == [] and ch.recheck == []
    assert (t.mac, t.object_id, t.unique_id, t.state, t.seen_by, t.last_ip) == (
        PHONE2, "srm_phone", "srm_presence_020000000008", "home", "router", "192.0.2.99")
    assert t.mac_history == [{"mac": PHONE, "until": "1970-01-01T00:16:55+00:00"}]
    assert ch.transitions == [] and K_PHONE in ch.devices
    assert ch.events == [{"event_type": "identity_followed", "name": "Phone", "old_mac": PHONE, "new_mac": PHONE2,
                          "tracker": "device_tracker.srm_phone", "reason": None}]
    # the old MAC is not a candidate once it comes back offline-listed, and the new MAC is indexed
    ch = p.on_poll_ok([rec(PHONE, False), rec(PHONE2), rec(PC, name="PC")], 1030)
    assert ch.events == [] and ch.new == []


def test_follow_when_old_mac_not_listed_at_all():
    p = seeded()
    ch = p.on_poll_ok([rec(PHONE2), rec(PC, name="PC")], 1015)
    assert p.trackers[K_PHONE].mac == PHONE2 and [e["event_type"] for e in ch.events] == ["identity_followed"]


def test_pending_then_follow_when_old_mac_goes_offline_within_window():
    p = seeded()
    both = [rec(PHONE), rec(PHONE2, ip="192.0.2.99"), rec(PC, name="PC")]
    for now in (1015, 1100, 1299):
        ch = p.on_poll_ok(both, now)
        assert ch.new == [] and ch.events == [] and K_PHONE in p.trackers and len(p.trackers) == 2
    ch = p.on_poll_ok([rec(PHONE, False), rec(PHONE2), rec(PC, name="PC")], 1300)
    assert p.trackers[K_PHONE].mac == PHONE2 and ch.events[0]["event_type"] == "identity_followed"
    assert p.trackers[K_PHONE].state == "home"


def test_pending_expires_into_new_tracker_and_possible_same_device():
    p = seeded()
    both = [rec(PHONE), rec(PHONE2, ip="192.0.2.99"), rec(PC, name="PC")]
    p.on_poll_ok(both, 1015)  # pending since 1015
    p.on_poll_ok(both, 1314)
    ch = p.on_poll_ok(both, 1315)
    t = p.trackers["020000000009"]
    assert ch.new == ["020000000009"] and t.object_id == "srm_phone_0009" and t.state == "home"
    assert p.trackers[K_PHONE].mac == PHONE
    assert ch.events == [{"event_type": "possible_same_device", "name": "Phone", "old_mac": PHONE,
                          "new_mac": PHONE2, "tracker": "device_tracker.srm_phone_0009",
                          "reason": "old_mac_online"}]
    # the event is published once only
    assert p.on_poll_ok(both, 1330).events == []


def test_pending_window_restarts_if_candidate_disappears():
    p = seeded()
    both = [rec(PHONE), rec(PHONE2), rec(PC, name="PC")]
    p.on_poll_ok(both, 1015)
    p.on_poll_ok([rec(PHONE), rec(PC, name="PC")], 1200)
    ch = p.on_poll_ok(both, 1320)
    assert ch.new == [] and len(p.trackers) == 2


def test_name_not_unique_creates_tracker_with_possible_same_device():
    p = make()
    p.on_poll_ok([rec(PHONE, name="Galaxy-S21-5G")], 1000)
    history = [rec(PHONE, False, name="Galaxy-S21-5G"), rec("02:00:00:00:00:20", False, name="Galaxy-S21-5G"),
               rec("02:00:00:00:00:21", False, name="Galaxy-S21-5G"), rec(PHONE2, name="Galaxy-S21-5G")]
    ch = p.on_poll_ok(history, 1015)
    assert len(p.trackers) == 2 and p.trackers[K_PHONE].mac == PHONE  # history records are not trackers
    assert ch.events[0]["reason"] == "name_not_unique" and ch.events[0]["old_mac"] == PHONE
    assert p.trackers["020000000009"].object_id == "srm_galaxy_s21_5g_0009"


def test_name_not_unique_two_iphones_history():
    p = make()
    p.on_poll_ok([rec(PHONE, name="iPhone")], 1000)
    ch = p.on_poll_ok([rec(PHONE, False, name="iPhone"), rec(PHONE3, False, name="iPhone"),
                       rec(PHONE2, name="iPhone")], 1015)
    assert [e["reason"] for e in ch.events] == ["name_not_unique"] and len(p.trackers) == 2


def test_history_macs_of_the_tracker_do_not_break_uniqueness():
    p = seeded()
    p.on_poll_ok([rec(PHONE2), rec(PC, name="PC")], 1015)  # follow to PHONE2
    ch = p.on_poll_ok([rec(PHONE, False), rec(PHONE2, False), rec(PHONE3), rec(PC, name="PC")], 1030)
    assert p.trackers[K_PHONE].mac == PHONE3
    assert [e["event_type"] for e in ch.events] == ["identity_followed"]
    assert [h["mac"] for h in p.trackers[K_PHONE].mac_history] == [PHONE, PHONE2]


def test_two_simultaneous_candidates_with_the_same_name_never_follow():
    p = seeded()
    ch = p.on_poll_ok([rec(PHONE, False), rec(PHONE2), rec(PHONE3), rec(PC, name="PC")], 1015)
    assert len(p.trackers) == 4 and p.trackers[K_PHONE].mac == PHONE
    assert [e["reason"] for e in ch.events] == ["name_not_unique", "name_not_unique"]


@pytest.mark.parametrize("name", ["", "   ", "02:00:00:00:00:08", "02-00-00-00-00-08", "020000000008"])
def test_empty_or_mac_like_name_never_follows(name):
    p = make()
    p.on_poll_ok([rec(PHONE, name=name)], 1000)
    ch = p.on_poll_ok([rec(PHONE, False, name=name), rec(PHONE2, name=name)], 1015)
    assert len(p.trackers) == 2 and ch.events == [] and p.trackers[K_PHONE].mac == PHONE


def test_two_trackers_with_the_same_name_never_follow():
    p = make()
    p.on_poll_ok([rec(PHONE, name="Tab"), rec(PHONE2, name="Tab")], 1000)  # both created, no history
    assert len(p.trackers) == 2
    ch = p.on_poll_ok([rec(PHONE, False, name="Tab"), rec(PHONE2, False, name="Tab"), rec(PHONE3, name="Tab")], 1015)
    assert len(p.trackers) == 3
    assert ch.events == [{"event_type": "possible_same_device", "name": "Tab", "old_mac": None, "new_mac": PHONE3,
                          "tracker": "device_tracker.srm_tab_000a", "reason": "name_not_unique"}]


def test_name_match_is_exact():
    p = seeded()
    ch = p.on_poll_ok([rec(PHONE, False), rec(PHONE2, name="phone"), rec(PC, name="PC")], 1015)
    assert len(p.trackers) == 3 and ch.events == []


def test_returning_old_mac_after_follow_gets_its_own_tracker_key():
    p = seeded()
    p.on_poll_ok([rec(PHONE2), rec(PC, name="PC")], 1015)  # followed away from PHONE
    p.on_poll_ok([rec(PHONE2, False), rec(PHONE, name="Other"), rec(PC, name="PC")], 1030)
    assert sorted(p.trackers) == [K_PC, K_PHONE, K_PHONE + "_2"]
    assert p.trackers[K_PHONE + "_2"].unique_id == "srm_presence_020000000008_2"


# -- persistence -----------------------------------------------------------


def test_persist_and_restore_v2():
    p = seeded()
    p.on_poll_ok([rec(PHONE, False, band="5G"), rec(PC, name="PC")], 1300)
    p.on_poll_ok([rec(PHONE2, band="5G"), rec(PC, name="PC")], 1301)
    p.on_recheck([], {}, [rec(PHONE2, False), rec(PC, name="PC")], 1302)
    saved = p.to_dict()
    assert saved["version"] == 2 and set(saved["trackers"]) == {K_PHONE, K_PC}
    q = make()
    q.restore(saved)
    t = q.trackers[K_PHONE]
    assert (t.mac, t.object_id, t.state, t.router_name, t.migrated) == (PHONE2, "srm_phone", "home", "Phone", False)
    assert [h["mac"] for h in t.mac_history] == [PHONE]
    assert q.to_dict() == saved
    assert q.on_poll_ok([rec(PHONE2), rec(PC, name="PC")], 1400).new == []  # MAC index rebuilt


def test_restore_v1_keeps_ids_and_mac():
    v1 = {"router_misses": 4, "devices": {
        "phone": {"name": "Phone", "mac": PHONE.upper(), "extra": False, "state": "home", "last_seen": 900.0,
                  "last_ip": "192.0.2.56", "seen_by": "probe", "router_misses": 4, "attrs": {"band": "5G", "x": 1}},
        "mac_a85e45000001": {"name": "tv", "mac": "a8:5e:45:00:00:01", "extra": True, "state": "not_home"},
    }}
    p = make()
    p.restore(v1)
    t = p.trackers["phone"]
    assert (t.object_id, t.unique_id, t.entity_id, t.mac, t.state, t.migrated) == (
        "srm_phone", "srm_presence_phone", "device_tracker.srm_phone", PHONE, "home", True)
    assert t.attrs == {"band": "5G"} and p.router_misses == 4
    assert p.trackers["mac_a85e45000001"].object_id == "srm_mac_a85e45000001"
    # the saved option name is only a placeholder: the first hostname replaces it and does not trigger a follow
    ch = p.on_poll_ok([rec(PHONE, name="Galaxy-S21"), rec(PHONE2, name="Phone")], 1000)
    assert p.trackers["phone"].router_name == "Galaxy-S21" and ch.renamed == ["phone"]
    assert "020000000009" in p.trackers and ch.events == []
    assert p.to_dict()["version"] == 2 and p.to_dict()["trackers"]["phone"]["migrated"] is True


def test_no_state_means_router_name_ids():
    p = make()
    p.restore({})
    assert p.trackers == {}
    p.on_poll_ok([rec(PHONE, name="My iPhone")], 1000)
    assert p.trackers[K_PHONE].object_id == "srm_my_iphone"


@pytest.mark.parametrize("saved", [
    {"version": 3, "trackers": {}}, {"version": 2, "trackers": []}, {"junk": 1}, {"version": 2},
    {"router_misses": "x", "devices": {}},
])
def test_unknown_or_corrupt_state_starts_empty_with_warning(saved, caplog):
    p = make()
    with caplog.at_level(logging.WARNING, logger="srm_presence"):
        p.restore(saved)
    assert p.trackers == {} and any(r.levelno == logging.WARNING for r in caplog.records)


def test_corrupt_entry_is_skipped_others_restored(caplog):
    saved = seeded().to_dict()
    saved["trackers"]["bad"] = {"mac": None}
    saved["trackers"]["dup"] = dict(saved["trackers"][K_PC], object_id="srm_dup")
    p = make()
    with caplog.at_level(logging.WARNING, logger="srm_presence"):
        p.restore(saved)
    assert sorted(p.trackers) == [K_PC, K_PHONE] and len(caplog.records) == 2
