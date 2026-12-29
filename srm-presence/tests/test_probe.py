import subprocess

from srm_presence.probe import probe

IP, MAC = "192.0.2.56", "02:00:00:00:00:08"
ROUTE = (0, "192.0.2.56 dev eth0 src 192.0.2.128 uid 0\n")
ARP_OK = (0, f"ARPING {IP}\n60 bytes from 02:00:00:00:00:08 ({IP}): index=0 time=3 msec\n"
             "Unicast reply from 192.0.2.56 [02:00:00:00:00:08]  3.1ms\nSent 2 probes\n")
ARP_OTHER = (0, "Unicast reply from 192.0.2.56 [AA:BB:CC:DD:EE:FF]  3.1ms\n")
ARP_NONE = (1, "ARPING 192.0.2.56\nSent 2 probes (2 broadcast(s))\nReceived 0 response(s)\n")
ARP_DENIED = (2, "arping: socket: Operation not permitted\n")
PING_OK = (0, "2 packets transmitted, 2 received\n")
PING_FAIL = (1, "2 packets transmitted, 0 received\n")
NEIGH = (0, "192.0.2.56 dev eth0 lladdr 02:00:00:00:00:08 REACHABLE\n")
NEIGH_OTHER = (0, "192.0.2.56 dev eth0 lladdr aa:bb:cc:dd:ee:ff REACHABLE\n")


def runner(answers):
    calls = []

    def run(argv, timeout):
        calls.append(argv)
        answer = answers[argv[0] if argv[0] != "ip" else f"ip {argv[1]}"]
        if isinstance(answer, Exception):
            raise answer
        return answer

    run.calls = calls
    return run


def answers(arp=ARP_NONE, ping=PING_FAIL, neigh=NEIGH, route=ROUTE):
    return {"ip -o": route, "arping": arp, "ping": ping, "ip neigh": neigh}


def test_arp_reply_with_expected_mac_is_seen():
    run = runner(answers(arp=ARP_OK))
    assert probe(IP, MAC.upper(), run) == "seen"
    assert run.calls[1] == ["arping", "-c", "2", "-w", "3", "-I", "eth0", IP]
    assert len(run.calls) == 2


def test_arp_reply_from_other_mac_falls_to_ping_and_is_not_seen():
    assert probe(IP, MAC, runner(answers(arp=ARP_OTHER))) == "not_seen"


def test_ping_ok_with_matching_neighbour_is_seen():
    run = runner(answers(ping=PING_OK))
    assert probe(IP, MAC, run) == "seen"
    assert ["ping", "-c", "2", "-W", "2", "-n", IP] in run.calls


def test_ping_ok_but_neighbour_is_another_mac_is_not_seen():
    assert probe(IP, MAC, runner(answers(ping=PING_OK, neigh=NEIGH_OTHER))) == "not_seen"


def test_nothing_answers_is_not_seen():
    assert probe(IP, MAC, runner(answers())) == "not_seen"


def test_missing_binary_is_unavailable():
    assert probe(IP, MAC, runner(answers(route=FileNotFoundError()))) == "unavailable"
    assert probe(IP, MAC, runner(answers(arp=FileNotFoundError()))) == "unavailable"


def test_permission_denied_on_both_is_unavailable():
    run = runner(answers(arp=ARP_DENIED, ping=(2, "ping: socket: Operation not permitted\n")))
    assert probe(IP, MAC, run) == "unavailable"


def test_arping_denied_but_ping_works():
    assert probe(IP, MAC, runner(answers(arp=ARP_DENIED, ping=PING_OK))) == "seen"


def test_no_route_is_unavailable():
    assert probe(IP, MAC, runner(answers(route=(2, "RTNETLINK answers: Network is unreachable\n")))) == "unavailable"


def test_timeouts_never_raise():
    boom = subprocess.TimeoutExpired("arping", 8)
    assert probe(IP, MAC, runner(answers(arp=boom, ping=boom))) == "not_seen"


def test_bad_arguments_are_unavailable_and_never_reach_the_shell():
    run = runner(answers())
    assert probe("192.0.2.56; rm -rf /", MAC, run) == "unavailable"
    assert probe(IP, "nonsense", run) == "unavailable"
    assert run.calls == []
