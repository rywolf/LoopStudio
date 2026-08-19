"""Discover video network sources of every kind, not just NDI.

Finds:
  - NDI            (TCP 5960)             -> resolved to real source names via the finder
  - RTSP cameras   (TCP 554 / 8554)       -> DESCRIBE to learn path + whether auth is needed
  - ONVIF / PTZ    (WS-Discovery mcast)   -> most IP/PTZ cams; yields the ONVIF service URL
  - RTMP servers   (TCP 1935)
  - HTTP/MJPEG     (TCP 80 / 8080 / 8000) -> only when the page looks like a camera

Strategy that stays fast on a /16:
  1. one full /16 sweep checking the two universal camera ports (554, 5960) per host
  2. ONVIF WS-Discovery multicast (one burst, finds ONVIF cams instantly)
  3. enrich every candidate (sweep hits + ARP neighbours + ONVIF hits) with the
     secondary ports and a lightweight identify step

Prints one JSON object:
  {"sources": [{"ip","kinds":[...],"name","url","note","auth"}], "scanned": N}
"""
import ipaddress
import json
import re
import socket
import struct
import subprocess
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor

PRIMARY = [554, 5960]                      # swept across the whole /16
SECONDARY = [8554, 1935, 80, 8080, 8000]   # probed only on candidates
CAMERA_OUIS = {"10-a5-62": "OBSBOT"}
EXTRA = [a for a in sys.argv[1:] if a]


def local_nets():
    nets = set()
    try:
        out = subprocess.run(["ipconfig"], capture_output=True, text=True, timeout=10).stdout
    except Exception:
        return nets
    ip = None
    for line in out.splitlines():
        m = re.search(r"IPv4 Address[ .]*: *([\d.]+)", line)
        if m:
            ip = m.group(1); continue
        m = re.search(r"Subnet Mask[ .]*: *([\d.]+)", line)
        if m and ip and not ip.startswith(("127.", "169.254.")):
            try:
                pfx = ipaddress.ip_network(f"{ip}/{m.group(1)}", strict=False).prefixlen
                nets.add(ipaddress.ip_network(f"{ip}/{max(pfx, 16)}", strict=False))
            except ValueError:
                pass
            ip = None
    return nets


def arp_table():
    hosts = {}
    try:
        out = subprocess.run(["arp", "-a"], capture_output=True, text=True, timeout=10).stdout
        for m in re.finditer(r"(\d+\.\d+\.\d+\.\d+)\s+([0-9a-f-]{17})\s+dynamic", out, re.I):
            hosts[m.group(1)] = m.group(2).lower()
    except Exception:
        pass
    return hosts


def port_open(ip, port, timeout=0.2):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        return s.connect_ex((ip, port)) == 0
    except Exception:
        return False
    finally:
        s.close()


def sweep_primary(ip):
    open_ports = [p for p in PRIMARY if port_open(ip, p)]
    return (ip, open_ports) if open_ports else None


def onvif_discover():
    """WS-Discovery multicast Probe for ONVIF NetworkVideoTransmitter devices."""
    found = {}
    probe = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<e:Envelope xmlns:e="http://www.w3.org/2003/05/soap-envelope" '
        'xmlns:w="http://schemas.xmlsoap.org/ws/2004/08/addressing" '
        'xmlns:d="http://schemas.xmlsoap.org/ws/2005/04/discovery" '
        'xmlns:dn="http://www.onvif.org/ver10/network/wsdl">'
        '<e:Header><w:MessageID>uuid:%s</w:MessageID>'
        '<w:To e:mustUnderstand="true">urn:schemas-xmlsoap-org:ws:2005:04:discovery</w:To>'
        '<w:Action e:mustUnderstand="true">'
        'http://schemas.xmlsoap.org/ws/2005/04/discovery/Probe</w:Action></e:Header>'
        '<e:Body><d:Probe><d:Types>dn:NetworkVideoTransmitter</d:Types></d:Probe></e:Body>'
        '</e:Envelope>' % uuid.uuid4()
    )
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.settimeout(3)
    try:
        s.bind(("0.0.0.0", 0))
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        for _ in range(2):
            s.sendto(probe.encode(), ("239.255.255.250", 3702))
        import time
        t0 = time.time()
        while time.time() - t0 < 3:
            try:
                data, addr = s.recvfrom(65535)
            except socket.timeout:
                break
            xa = re.findall(r"XAddrs>([^<]+)", data.decode(errors="ignore"))
            found[addr[0]] = (xa[0].split()[0] if xa else "")
    except Exception:
        pass
    finally:
        s.close()
    return found


def rtsp_probe(ip, port):
    """OPTIONS confirms RTSP regardless of stream path; DESCRIBE reveals auth. Returns (ok, needs_auth)."""
    try:
        s = socket.create_connection((ip, port), timeout=1.5)
        s.sendall(("OPTIONS rtsp://%s:%d RTSP/1.0\r\nCSeq: 1\r\n\r\n" % (ip, port)).encode())
        resp = s.recv(1024).decode(errors="ignore")
        if "RTSP/1.0" not in resp:
            s.close(); return False, False
        s.sendall(("DESCRIBE rtsp://%s:%d/ RTSP/1.0\r\nCSeq: 2\r\n\r\n" % (ip, port)).encode())
        d = s.recv(1024).decode(errors="ignore")
        s.close()
        return True, ("401" in d or "Unauthorized" in d)
    except Exception:
        return False, False


def http_is_camera(ip, port):
    try:
        s = socket.create_connection((ip, port), timeout=1.5)
        s.sendall(("GET / HTTP/1.0\r\nHost: %s\r\n\r\n" % ip).encode())
        data = s.recv(4000).decode(errors="ignore")
        s.close()
        low = data.lower()
        hints = ("mjpeg", "ipcam", "netcam", "webcam", "onvif", "rtsp", "camera",
                 "axis", "hikvision", "dahua", "obsbot", "video", "streaming")
        if any(h in low for h in hints):
            srv = re.search(r"server: *(.+)", low)
            return srv.group(1).strip()[:30] if srv else "http camera"
    except Exception:
        pass
    return None


def ndi_sources():
    try:
        import time
        from cyndilib.finder import Finder
        f = Finder(); f.open()
        seen = set(); t0 = time.time()
        while time.time() - t0 < 2.5:
            time.sleep(0.4); seen.update(f.get_source_names())
        f.close()
        return sorted(seen)
    except Exception:
        return []


def main():
    arp = arp_table()
    cands = set(arp) | set(EXTRA)
    for net in local_nets():
        cands.update(str(h) for h in net.hosts())
    cands.discard("")

    # 1) fast /16 sweep on the two universal camera ports
    with ThreadPoolExecutor(max_workers=1500) as ex:
        prim = {ip: ports for ip, ports in (r for r in ex.map(sweep_primary, sorted(cands)) if r)}

    # 2) ONVIF multicast (parallel-ish; quick)
    onvif = onvif_discover()

    # 3) enrich candidates: hosts with any primary hit, ONVIF hits, ARP cameras
    enrich = set(prim) | set(onvif) | {ip for ip, mac in arp.items() if mac[:8] in CAMERA_OUIS}

    def identify(ip):
        kinds, url, note, auth = [], "", "", False
        ports = prim.get(ip, [])
        # secondary probes
        for p in SECONDARY:
            if port_open(ip, p):
                ports = ports + [p]
        if 5960 in ports:
            kinds.append("NDI")
        for rp in (554, 8554):
            if rp in ports:
                ok, needs = rtsp_probe(ip, rp)
                if ok:
                    kinds.append("RTSP")
                    auth = auth or needs
                    url = "rtsp://%s%s/" % (ip, "" if rp == 554 else ":%d" % rp)
                    break
        if ip in onvif:
            kinds.append("ONVIF")
            note = onvif[ip]
            if not url:
                url = "rtsp://%s/" % ip
        if 1935 in ports:
            kinds.append("RTMP")
        if not kinds:
            for hp in (80, 8080, 8000):
                if hp in ports:
                    sig = http_is_camera(ip, hp)
                    if sig:
                        kinds.append("HTTP"); note = sig
                        url = "http://%s%s/" % (ip, "" if hp == 80 else ":%d" % hp)
                    break
        if arp.get(ip, "")[:8] in CAMERA_OUIS:
            note = (CAMERA_OUIS[arp[ip][:8]] + (" - " + note if note else ""))
        return {"ip": ip, "kinds": kinds, "url": url, "note": note, "auth": auth} if kinds else None

    with ThreadPoolExecutor(max_workers=64) as ex:
        found = [r for r in ex.map(identify, sorted(enrich)) if r]

    # 4) attach resolved NDI source names to NDI hosts (best-effort: names aren't IP-keyed)
    names = ndi_sources()
    result = {"sources": found, "ndi_names": names, "scanned": len(cands)}
    print(json.dumps(result), flush=True)


if __name__ == "__main__":
    main()
