"""Active NDI network sweep.

Discovery via mDNS is blocked on Public-profile Wi-Fi, and DHCP moves the cameras
around, so instead of remembering stale individual IPs we re-derive live targets
every run:
  1. candidate hosts = local /24s + the /24 of every ARP neighbour + any user extra IP.
     ARP is live, so wherever a camera roamed via DHCP it still appears here → its
     whole /24 gets swept, and stale addresses simply stop responding.
  2. probe TCP 5960 (NDI) concurrently; known camera vendor MACs (OBSBOT 10:a5:62)
     are always probed even on non-NDI ports.
  3. hand responders to the NDI finder as direct addresses and report every source.

Prints one JSON object:
  {"hosts": [...ndi hosts...], "sources": [...names...], "cameras": [...vendor hits...], "scanned": N}
"""
import ipaddress
import json
import re
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

NDI_PORT = 5960
TIMEOUT = 0.20
WORKERS = 1500
EXTRA_SUBNETS = [a for a in sys.argv[1:] if a]   # e.g. "10.0.203.233" → also sweep 10.0.203.0/24
CAMERA_OUIS = {"10-a5-62": "OBSBOT", "10:a5:62": "OBSBOT"}   # known NDI camera vendors


def local_subnets_full():
    """Local IPv4 networks, capped at /16 (~65k hosts) so a full sweep stays bounded."""
    nets = set()
    try:
        out = subprocess.run(["ipconfig"], capture_output=True, text=True, timeout=10).stdout
    except Exception:
        return nets
    ip = None
    for line in out.splitlines():
        m = re.search(r"IPv4 Address[ .]*: *([\d.]+)", line)
        if m:
            ip = m.group(1)
            continue
        m = re.search(r"Subnet Mask[ .]*: *([\d.]+)", line)
        if m and ip and not ip.startswith(("127.", "169.254.")):
            try:
                pfx = ipaddress.ip_network(f"{ip}/{m.group(1)}", strict=False).prefixlen
                net = ipaddress.ip_network(f"{ip}/{max(pfx, 16)}", strict=False)
                nets.add(net)
            except ValueError:
                pass
            ip = None
    return nets


def arp_table():
    """Return {ip: mac} for dynamic ARP entries (live neighbours)."""
    hosts = {}
    try:
        out = subprocess.run(["arp", "-a"], capture_output=True, text=True, timeout=10).stdout
        for m in re.finditer(r"(\d+\.\d+\.\d+\.\d+)\s+([0-9a-f-]{17})\s+dynamic", out, re.I):
            hosts[m.group(1)] = m.group(2).lower()
    except Exception:
        pass
    return hosts


def is_camera_mac(mac):
    return mac[:8] in CAMERA_OUIS


def probe(ip):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(TIMEOUT)
    try:
        return ip if s.connect_ex((ip, NDI_PORT)) == 0 else None
    except Exception:
        return None
    finally:
        s.close()


def main():
    arp = arp_table()
    cameras = [ip for ip, mac in arp.items() if is_camera_mac(mac)]   # ARP-live camera IPs, always current

    # Sweep the FULL reachable network on the NDI port — the only way to catch a source
    # on a subnet this PC hasn't talked to. Whole /16 on one port ≈ 20s at high concurrency.
    # (Nets wider than /16 are capped to /16 to stay bounded.)
    cands = set()
    for net in local_subnets_full():
        cands.update(str(h) for h in net.hosts())
    for ip in EXTRA_SUBNETS:
        try:
            cands.update(str(h) for h in ipaddress.ip_network(ip + "/24", strict=False).hosts())
        except ValueError:
            pass
    cands.update(arp)          # ARP neighbours on any subnet
    cands.discard("")
    cands = sorted(cands, key=lambda x: tuple(int(p) for p in x.split(".")))

    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        hits = [h for h in ex.map(probe, cands) if h]
    # always include ARP-identified cameras even if their port probe raced
    hits = sorted(set(hits) | set(cameras), key=lambda x: tuple(int(p) for p in x.split(".")))

    sources = []
    try:
        from cyndilib.finder import Finder
        f = Finder()
        f.open()
        seen = set()
        t0 = time.time()
        while time.time() - t0 < 2.5:
            time.sleep(0.4)
            seen.update(f.get_source_names())
        f.close()
        sources = sorted(seen)
    except Exception:
        pass

    cam_named = ["%s (%s)" % (ip, CAMERA_OUIS[arp[ip][:8]]) for ip in cameras]
    print(json.dumps({"hosts": hits, "sources": sources, "cameras": cam_named,
                      "scanned": len(cands)}), flush=True)


if __name__ == "__main__":
    main()
