"""Active NDI network sweep.

Discovery via mDNS is blocked on Public-profile Wi-Fi, so instead:
  1. build a candidate host list — every address on the local /24 subnets, the /24 of
     each configured extra IP, and every host already in the ARP table
  2. probe TCP 5960 (NDI's discovery/messaging port) concurrently
  3. hand the responders to the NDI finder as direct addresses and report every source

Prints one JSON object: {"hosts": [...ndi hosts...], "sources": [...names...], "scanned": N}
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
TIMEOUT = 0.35
EXTRA_SUBNETS = [a for a in sys.argv[1:] if a]   # e.g. "10.0.203.233" → sweep 10.0.203.0/24


def local_subnets():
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
                net = ipaddress.ip_network(f"{ip}/{m.group(1)}", strict=False)
                # cap huge nets to the host's own /24 to keep the sweep fast
                if net.prefixlen < 24:
                    net = ipaddress.ip_network(f"{ip}/24", strict=False)
                nets.add(net)
            except ValueError:
                pass
            ip = None
    return nets


def arp_hosts():
    hosts = set()
    try:
        out = subprocess.run(["arp", "-a"], capture_output=True, text=True, timeout=10).stdout
        for m in re.finditer(r"(\d+\.\d+\.\d+\.\d+)\s+([0-9a-f-]{17})\s+dynamic", out, re.I):
            hosts.add(m.group(1))
    except Exception:
        pass
    return hosts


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
    cands = set(arp_hosts())
    for net in local_subnets():
        cands.update(str(h) for h in net.hosts())
    for a in EXTRA_SUBNETS:
        try:
            net = ipaddress.ip_network(a + "/24", strict=False)
            cands.update(str(h) for h in net.hosts())
        except ValueError:
            pass
    cands.discard("")
    cands = sorted(cands, key=lambda x: tuple(int(p) for p in x.split(".")))

    with ThreadPoolExecutor(max_workers=256) as ex:
        hits = [h for h in ex.map(probe, cands) if h]

    sources = []
    try:
        from cyndilib.finder import Finder
        f = Finder()
        f.open()
        seen = set()
        t0 = time.time()
        while time.time() - t0 < 4:
            time.sleep(0.5)
            seen.update(f.get_source_names())
        f.close()
        sources = sorted(seen)
    except Exception:
        pass

    print(json.dumps({"hosts": hits, "sources": sources, "scanned": len(cands)}), flush=True)


if __name__ == "__main__":
    main()
