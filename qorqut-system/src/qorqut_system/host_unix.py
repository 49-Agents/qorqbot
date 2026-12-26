import ipaddress
from pathlib import Path
import re


def _unescape(value):
    return re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), value)


def mounts():
    found = []
    with open("/proc/self/mountinfo", encoding="utf-8") as table:
        for line in table:
            place, volume = (half.split() for half in line.rstrip().split(" - ", 1))
            found.append({"mount_id": place[0], "root": _unescape(place[3]), "mountpoint": _unescape(place[4]),
                          "options": place[5].split(",") + volume[2].split(","), "filesystem": volume[0],
                          "source": _unescape(volume[1])})
    return found


def local_addresses():
    routes = Path("/proc/net/fib_trie").read_text().splitlines()
    interfaces = Path("/proc/net/if_inet6").read_text().splitlines()
    # The trie names an address on the line above its "/32 host LOCAL" entry.
    return ({str(ipaddress.ip_address(above.split()[-1])) for above, line in zip(routes, routes[1:])
             if "/32 host LOCAL" in line}
            | {str(ipaddress.IPv6Address(int(line.split()[0], 16))) for line in interfaces})
