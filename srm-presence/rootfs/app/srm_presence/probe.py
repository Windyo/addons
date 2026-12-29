"""Independent recheck of one IP/MAC pair from this host: ARP (MAC must match), then ICMP + neighbour table."""
import ipaddress
import re
import subprocess
from collections.abc import Callable

Runner = Callable[[list[str], float], tuple[int, str]]

MAC_RE = re.compile(r"^[0-9a-f]{2}(:[0-9a-f]{2}){5}$")
DENIED = ("operation not permitted", "permission denied")


def run_command(argv: list[str], timeout: float) -> tuple[int, str]:
    """Raises OSError (binary missing) or subprocess.TimeoutExpired."""
    done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
    return done.returncode, done.stdout + done.stderr


def _denied(output: str) -> bool:
    return any(text in output.lower() for text in DENIED)


def probe(ip: str, mac: str, runner: Runner = run_command) -> str:
    """Return "seen", "not_seen" or "unavailable". Never raises."""
    mac = mac.lower()
    try:
        ipaddress.ip_address(ip)
    except ValueError:
        return "unavailable"
    if not MAC_RE.match(mac):
        return "unavailable"

    def run(argv: list[str], timeout: float) -> tuple[int, str] | None:
        try:
            return runner(argv, timeout)
        except subprocess.TimeoutExpired:
            return None
        except OSError:
            raise _Unavailable from None

    try:
        route = run(["ip", "-o", "route", "get", ip], 5)
        iface = re.search(r"\bdev (\S+)", route[1]) if route and route[0] == 0 else None
        if iface is None:
            return "unavailable"
        arp_ok = _arp_seen(run(["arping", "-c", "2", "-w", "3", "-I", iface.group(1), ip], 8), ip, mac)
        if arp_ok is True:
            return "seen"
        ping = run(["ping", "-c", "2", "-W", "2", "-n", ip], 8)
        ping_denied = ping is not None and _denied(ping[1])
        if arp_ok is None and ping_denied:
            return "unavailable"
        if ping is not None and ping[0] == 0:
            neigh = run(["ip", "neigh", "show", ip], 5)
            if neigh and re.search(rf"\blladdr {re.escape(mac)}\b", neigh[1].lower()):
                return "seen"
        return "not_seen"
    except _Unavailable:
        return "unavailable"


class _Unavailable(Exception):
    pass


def _arp_seen(result: tuple[int, str] | None, ip: str, mac: str) -> bool | None:
    """True: matching reply. False: no matching reply. None: arping unusable (permission)."""
    if result is None:
        return False
    if _denied(result[1]):
        return None
    for line in result[1].splitlines():
        found = re.search(r"reply from \S+ \[([0-9A-Fa-f:]{17})\]", line)
        if found and found.group(1).lower() == mac:
            return True
    return False
