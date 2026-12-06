#!/usr/bin/env python3
"""Prometheus exporter for Sagemcom routers with the GUI 2.0 JSON API (/cgi/json-req, XMO).

Every POLL_SECONDS it logs in (once, keeping the session) and reads, through /cgi/json-req, the
blocks listed in COLLECT: Wi-Fi radios and clients, the host table, device info (uptime, memory,
load), WAN (PPPoE), the optical (PON) module, LAN ports and the last neighbor Wi-Fi scan. Then it
serves the last snapshot on /metrics. Only the standard library: the image is plain python:alpine.

Neighbor scan (the router listens on every channel for ~2 s, clients see a short latency spike,
no loss): nightly at NEIGHBOR_SCAN_AT (HH:MM, local time; empty = never) and on demand:
    docker exec sagemcom-router-exporter python sagemcom_router_exporter.py scan
The result stays on the router and is read on every poll (block `neighbors`).

Settings: environment variables (see README.md); each may also come from a JSON file named by
CONFIG_FILE (keys in lower case: router_url, port, poll_seconds, collect, credentials_file,
host_names, wan_interface, data_dir, neighbor_scan_at, listen_address). The environment wins.
Credentials: ROUTER_USER and ROUTER_PASSWORD, from CREDENTIALS_FILE (KEY=VALUE lines, parsed
literally, so any characters in the password work) or from the environment.
State in DATA_DIR: hosts_first_seen.json (when each MAC first appeared; hosts present at the very
first run are the baseline and get no timestamp) and neighbor_scan.json (time of the last scan).
"""
import hashlib
import json
import os
import random
import re
import sys
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

def load_config(path):
    if not path:
        return {}
    with open(path, encoding="utf-8") as f:
        return json.load(f)


CONFIG = load_config(os.environ.get("CONFIG_FILE"))


def setting(env, key, default):
    """Environment variable first, then the JSON config file, then the default."""
    value = os.environ.get(env)
    if value is not None and value.strip():
        return value.strip()
    value = CONFIG.get(key)
    return default if value is None else value


def as_list(value):
    """'a, b' or ['a', 'b'] -> ['a', 'b']."""
    items = value.split(",") if isinstance(value, str) else (value or [])
    return [str(i).strip() for i in items if str(i).strip()]


def as_names(value):
    """'192.168.1.10=nas, 192.168.1.20=laptop' or {ip: name} -> {ip: name}."""
    if isinstance(value, dict):
        return {str(k): str(v) for k, v in value.items()}
    pairs = (item.split("=", 1) for item in as_list(value) if "=" in item)
    return {ip.strip(): name.strip() for ip, name in pairs}


ROUTER_URL = str(setting("ROUTER_URL", "router_url", "")).rstrip("/")
PORT = int(setting("PORT", "port", 9871))
LISTEN_ADDRESS = setting("LISTEN_ADDRESS", "listen_address", "0.0.0.0")
POLL_SECONDS = max(30, int(setting("POLL_SECONDS", "poll_seconds", 120)))
WAN_INTERFACE = setting("WAN_INTERFACE", "wan_interface", "") or "IP_DATA"
DATA_DIR = setting("DATA_DIR", "data_dir", "") or "/data"
NEIGHBOR_SCAN_AT = str(setting("NEIGHBOR_SCAN_AT", "neighbor_scan_at", "")).strip()
CREDENTIALS_FILE = setting("CREDENTIALS_FILE", "credentials_file", "")
NEIGHBOR_XPATH = "Device/WiFi/NeighboringWiFiDiagnostic"
# Blocks requested from the router per poll -> xpaths. A disabled block is not requested at all.
SECTIONS = {
    "device_info": ["Device/DeviceInfo"],
    "radios": ["Device/WiFi/Radios"],
    "wifi_clients": ["Device/WiFi/Radios", "Device/WiFi/SSIDs", "Device/WiFi/AccessPoints"],
    "hosts": ["Device/Hosts/Hosts"],
    "steering": ["Device/WiFi/SmartHandoverSettings/Policies"],
    "wan": [f"Device/IP/Interfaces/Interface[Alias='{WAN_INTERFACE}']", "Device/PPP/Interfaces"],
    "optical": ["Device/Optical/Interfaces", "Device/Optical/G988/GponState"],
    "lan_ports": ["Device/Ethernet/Interfaces"],
    "neighbors": ["Device/WiFi/Radios", NEIGHBOR_XPATH],
}
COLLECT = [s for s in (as_list(setting("COLLECT", "collect", "")) or list(SECTIONS)) if s in SECTIONS]
XPATHS = list(dict.fromkeys(xp for s in COLLECT for xp in SECTIONS[s]))
HOST_NAMES = as_names(setting("HOST_NAMES", "host_names", {}))
MAC_RE = re.compile(r"^([0-9a-f]{2}[:-]){5}[0-9a-f]{2}$", re.I)


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


def strip_trailing_commas(text):
    """The router's JSON sometimes has `,}` / `,]`. Drop such commas, leaving string contents intact."""
    out, in_str, esc_next, pending = [], False, False, None
    for ch in text:
        if in_str:
            out.append(ch)
            if esc_next:
                esc_next = False
            elif ch == "\\":
                esc_next = True
            elif ch == '"':
                in_str = False
            continue
        if pending is not None:
            if ch in " \t\r\n":
                pending.append(ch)
                continue
            if ch not in "}]":
                out.append(",")
            out.extend(pending)
            pending = None
        if ch == ",":
            pending = []
            continue
        if ch == '"':
            in_str = True
        out.append(ch)
    if pending is not None:
        out.append(",")
        out.extend(pending)
    return "".join(out)


def parse_json(raw):
    text = raw.decode("utf-8", "replace")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return json.loads(strip_trailing_commas(text))


def read_credentials(path=None):
    """ROUTER_USER / ROUTER_PASSWORD from the KEY=VALUE file `path`, or from the environment without one."""
    creds = {}
    if path:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.rstrip("\r\n")
                if not line or line.lstrip().startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                creds[k.strip()] = v
    else:
        creds = os.environ
    user, password = creds.get("ROUTER_USER", ""), creds.get("ROUTER_PASSWORD", "")
    if not user or not password or "<no value>" in (user, password):
        raise RuntimeError("ROUTER_USER / ROUTER_PASSWORD are missing in " + (path or "the environment"))
    return user, password


class RouterSession:
    """Sagemcom XMO JSON API: sha512 digest auth, one session reused between polls."""

    def __init__(self, url, user, password):
        self.url, self.user = url, user
        self.pass_hash = self._h(password)
        self.sid, self.rid, self.nonce = 0, -1, ""

    @staticmethod
    def _h(s):
        return hashlib.sha512(s.encode()).hexdigest()

    def _call(self, actions, priority=False):
        self.rid += 1
        cnonce = random.randint(0, 2**31)
        cred_hash = self._h(f"{self.user}:{self.nonce}:{self.pass_hash}")
        auth = self._h(f"{cred_hash}:{self.rid}:{cnonce}:JSON:/cgi/json-req")
        req = {"request": {"id": self.rid, "session-id": self.sid, "priority": priority,
                           "actions": actions, "cnonce": cnonce, "auth-key": auth}}
        data = urllib.parse.urlencode({"req": json.dumps(req)}).encode()
        with urllib.request.urlopen(urllib.request.Request(self.url + "/cgi/json-req", data=data), timeout=20) as r:
            reply = parse_json(r.read())["reply"]
        err = (reply.get("error") or {}).get("description", "")
        if err and err != "XMO_REQUEST_NO_ERR":
            raise RuntimeError("router: " + err)
        return reply

    def login(self):
        self.sid, self.rid, self.nonce = 0, -1, ""
        reply = self._call([{"id": 0, "method": "logIn", "parameters": {
            "user": self.user, "persistent": True,
            "session-options": {"nss": [{"name": "gtw", "uri": "http://sagemcom.com/gateway-data"}],
                                "language": "ident", "context-flags": {"get-content-name": True, "local-time": True},
                                "capability-depth": 0, "capability-flags": {},
                                "time-format": "ISO_8601", "write-only-string": "_XMO_WRITE_ONLY_",
                                "undefined-write": "_XMO_UNDEFINED_"}}}], priority=True)
        params = reply["actions"][0]["callbacks"][0]["parameters"]
        self.sid, self.nonce = params["id"], params["nonce"]

    def get_many(self, xpaths):
        actions = [{"id": i, "method": "getValue", "xpath": xp, "options": {}} for i, xp in enumerate(xpaths)]
        reply = self._call(actions)
        out = {}
        for xp, action in zip(xpaths, reply["actions"]):
            err = (action.get("error") or {}).get("description", "")
            if err and err != "XMO_NO_ERR":
                raise RuntimeError(f"router {xp}: {err}")
            out[xp] = action["callbacks"][0]["parameters"]["value"]
        return out

    def set_value(self, xpath, value):
        self._call([{"id": 0, "method": "setValue", "xpath": xpath, "parameters": {"value": value}}])

    def logout(self):
        try:
            self._call([{"id": 0, "method": "logOut"}])
        except Exception:
            pass


def load_state(name, default):
    try:
        with open(os.path.join(DATA_DIR, name), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_state(name, value):
    path = os.path.join(DATA_DIR, name)
    try:
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(value, f)
        os.replace(path + ".tmp", path)
    except OSError as e:
        log(f"cannot save {path}: {e}")


class HostRegistry:
    """When each MAC first showed up in the router's host table, persisted in data_dir.

    The hosts present at the very first run are the baseline: they are remembered with 0 and get
    no first-seen metric, so only devices that joined later stand out as new.
    """
    FILE = "hosts_first_seen.json"

    def __init__(self):
        self.state = load_state(self.FILE, None)

    def update(self, macs):
        now = int(time.time())
        if self.state is None:
            self.state = {"baseline": now, "hosts": {mac: 0 for mac in macs}}
            save_state(self.FILE, self.state)
            return
        new = [mac for mac in macs if mac not in self.state["hosts"]]
        for mac in new:
            self.state["hosts"][mac] = now
        if new:
            save_state(self.FILE, self.state)

    def first_seen(self, mac):
        return (self.state or {}).get("hosts", {}).get(mac) or None


HOSTS_SEEN = HostRegistry()


def neighbor_scan(session, wait_seconds=60):
    """Ask the router for a neighbor Wi-Fi scan (both bands) and wait until it is done."""
    session.set_value(NEIGHBOR_XPATH + "/DiagnosticsState", "REQUESTED")
    state, deadline = "REQUESTED", time.time() + wait_seconds
    while time.time() < deadline:
        time.sleep(2)
        state = session.get_many([NEIGHBOR_XPATH + "/DiagnosticsState"])[NEIGHBOR_XPATH + "/DiagnosticsState"]
        if state in ("COMPLETED", "ERROR"):
            break
    time.sleep(5)  # the router's own GUI also waits before reading Result
    save_state("neighbor_scan.json", {"ts": int(time.time()), "state": state})
    log(f"neighbor scan: {state}")
    return state


def esc(v):
    return str(v).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


class Metrics:
    def __init__(self):
        self.lines, self.meta, self.seen = [], {}, set()

    def add(self, name, value, labels=None, help_="", type_="gauge"):
        if value is None:
            return
        if name not in self.meta:
            self.meta[name] = (help_, type_)
        lab = ",".join(f'{k}="{esc(v)}"' for k, v in (labels or {}).items())
        if (name, lab) in self.seen:
            return  # a duplicate series would make Prometheus reject the whole scrape
        self.seen.add((name, lab))
        v = float(value)
        val = str(int(v)) if v.is_integer() else repr(v)
        self.lines.append((name, f"{name}{{{lab}}} {val}" if lab else f"{name} {val}"))

    def render(self):
        out, seen = [], set()
        for name, line in sorted(self.lines, key=lambda x: x[0]):
            if name not in seen:
                seen.add(name)
                h, t = self.meta[name]
                out.append(f"# HELP {name} {h}")
                out.append(f"# TYPE {name} {t}")
            out.append(line)
        return "\n".join(out) + "\n"


def num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def iso_ts(s):
    if not s or s.startswith("1-01-01") or s.startswith("0001"):
        return None
    try:
        return datetime.strptime(s, "%Y-%m-%dT%H:%M:%S%z").timestamp()
    except ValueError:
        return None


def link_of(layer1):
    """Device/Ethernet/Interfaces/Interface[PHY4] -> PHY4; .../Radio[RADIO5G] -> 5GHz."""
    m = re.search(r"\[([^\]]+)\]$", layer1 or "")
    alias = m.group(1) if m else ""
    if alias.startswith("RADIO"):
        return "2.4GHz" if "2G4" in alias else "5GHz" if "5G" in alias else alias
    return alias


def band_of(radio):
    b = (radio.get("SupportedFrequencyBands") or radio.get("OperatingFrequencyBand") or radio.get("Alias", "")).upper()
    if "2.4" in b or "2_4" in b or "2G4" in b:
        return "2.4GHz"
    if "5G" in b:
        return "5GHz"
    return "6GHz" if "6G" in b else b


def bandwidth_mhz(radio):
    m = re.search(r"(\d+)$", radio.get("CurrentOperatingChannelBandwidth") or "")
    if m:
        return int(m.group(1))
    m = re.match(r"(\d+)", radio.get("OperatingChannelBandwidth") or "")
    return int(m.group(1)) if m else None


def build(data):
    m = Metrics()
    for s in COLLECT:
        m.add("router_poll_section_enabled", 1, {"section": s}, "Data blocks requested per poll (COLLECT)")
    info = data.get("Device/DeviceInfo")
    info = info.get("DeviceInfo", info) if info else None
    if info:
        m.add("router_info", 1, {"model": info.get("ModelName", ""), "firmware": info.get("SoftwareVersion", ""),
                                 "hardware": info.get("HardwareVersion", "")}, "Router model and firmware")
        m.add("router_uptime_seconds", num(info.get("UpTime")), help_="Router uptime")
        m.add("router_reboot_count", num(info.get("RebootCount")), help_="Router reboot counter (as reported)")
        mem = info.get("MemoryStatus") or {}
        if num(mem.get("Total")):
            m.add("router_memory_total_bytes", num(mem.get("Total")) * 1024, help_="Router RAM")
            m.add("router_memory_free_bytes", num(mem.get("Free")) * 1024, help_="Router free RAM (without caches)")
        load = (info.get("ProcessStatus") or {}).get("LoadAverage") or {}
        for key, period in (("Load1", "1m"), ("Load5", "5m"), ("Load15", "15m")):
            m.add("router_load_average", num(load.get(key)), {"period": period}, "Router CPU load average")

    # Host table: names, IPs, wired/Wi-Fi, active flag.
    hosts = {}
    for h in data.get("Device/Hosts/Hosts") or []:
        mac = (h.get("PhysAddress") or "").lower()
        if not mac:
            continue
        ip = h.get("IPAddress") or ""
        name = HOST_NAMES.get(ip, "")
        if not name:
            for cand in (h.get("UserHostName"), h.get("HostName"), h.get("UserFriendlyName")):
                if cand and not MAC_RE.match(cand):
                    name = cand
                    break
        hosts[mac] = {"ip": ip, "name": name or ip or mac, "type": h.get("InterfaceType") or "", "active": bool(h.get("Active")),
                      "link": link_of(h.get("Layer1Interface")), "changed": iso_ts(h.get("ActiveLastChange"))}
    if "hosts" in COLLECT and hosts:
        HOSTS_SEEN.update(list(hosts))
    for mac, h in hosts.items():
        if not h["ip"]:
            continue
        lab = {"mac": mac, "ip": h["ip"], "name": h["name"], "interface": h["type"]}
        m.add("router_host_active", 1 if h["active"] else 0, lab, "Host seen by the router (1 = active now)")
        m.add("router_host_active_change_timestamp_seconds", h["changed"], dict(lab, link=h["link"]),
              "When the router last saw the host come or go (Unix time); link = LAN port or Wi-Fi band")
        m.add("router_host_first_seen_timestamp_seconds", HOSTS_SEEN.first_seen(mac), lab,
              "When the host first appeared in the router's table (only hosts new since the exporter's baseline)")

    radios, radio_channels = {}, {}
    for r in data.get("Device/WiFi/Radios") or []:
        band = band_of(r)
        radios[f"Device/WiFi/Radios/Radio[{r.get('Alias')}]"] = band
        radio_channels[band] = (num(r.get("Channel")), {int(c) for c in re.findall(r"\d+", r.get("ChannelsInUse") or "")})
        if "radios" not in COLLECT:
            continue  # radios fetched only to know the band of each client / our channels for neighbors
        lab = {"band": band}
        st = r.get("Stats") or {}
        m.add("router_wifi_radio_up", 1 if r.get("Status") == "UP" else 0, lab, "Wi-Fi radio status")
        m.add("router_wifi_radio_info", 1, dict(lab, channels_in_use=r.get("ChannelsInUse") or "",
                                                standards=r.get("OperatingStandards") or ""),
              "Channels covered by the current width, and Wi-Fi standards")
        m.add("router_wifi_radio_radar_detections", num(r.get("RadarDetections")), lab,
              "DFS radar detections reported by the radio (each one forces a channel change)")
        m.add("router_wifi_radio_channel", num(r.get("Channel")), lab, "Primary channel")
        m.add("router_wifi_radio_bandwidth_mhz", bandwidth_mhz(r), lab, "Current channel width, MHz")
        m.add("router_wifi_radio_auto_channel", 1 if r.get("AutoChannelEnable") else 0, lab, "Automatic channel selection")
        m.add("router_wifi_radio_noise_dbm", num(st.get("Noise")), lab, "Noise floor, dBm")
        m.add("router_wifi_radio_sent_bytes_total", num(st.get("BytesSent")), lab, "Bytes sent", "counter")
        m.add("router_wifi_radio_received_bytes_total", num(st.get("BytesReceived")), lab, "Bytes received", "counter")
        m.add("router_wifi_radio_sent_packets_total", num(st.get("PacketsSent")), lab, "Packets sent", "counter")
        m.add("router_wifi_radio_received_packets_total", num(st.get("PacketsReceived")), lab, "Packets received", "counter")
        m.add("router_wifi_radio_errors_total", num(st.get("ErrorsSent")), dict(lab, direction="sent"), "Errors", "counter")
        m.add("router_wifi_radio_errors_total", num(st.get("ErrorsReceived")), dict(lab, direction="received"), "Errors", "counter")

    ssids = {}
    for s in data.get("Device/WiFi/SSIDs") or []:
        ssids[f"Device/WiFi/SSIDs/SSID[{s.get('Alias')}]"] = (s.get("SSID", ""), radios.get(s.get("LowerLayers", ""), ""), s.get("Enable"))

    counts = {}
    for ap in data.get("Device/WiFi/AccessPoints") or []:
        ssid, band, enabled = ssids.get(ap.get("SSIDReference", ""), ("", "", False))
        if not enabled:
            continue
        for c in ap.get("AssociatedDevices") or []:
            if not c.get("Active"):
                continue  # the router keeps stale entries for both bands
            mac = (c.get("MACAddress") or "").lower()
            h = hosts.get(mac, {})
            lab = {"mac": mac, "name": h.get("name", mac), "ip": h.get("ip", ""), "band": band, "ssid": ssid}
            counts[(band, ssid)] = counts.get((band, ssid), 0) + 1
            st = c.get("Stats") or {}
            m.add("router_wifi_client_signal_dbm", num(c.get("SignalStrength")), lab, "Client signal as heard by the router, dBm")
            m.add("router_wifi_client_downlink_rate_mbps", (num(c.get("LastDataDownlinkRate")) or 0) / 1000, lab, "Last downlink PHY rate, Mbit/s")
            m.add("router_wifi_client_uplink_rate_mbps", (num(c.get("LastDataUplinkRate")) or 0) / 1000, lab, "Last uplink PHY rate, Mbit/s")
            m.add("router_wifi_client_associated_since_seconds", iso_ts(c.get("AssociationTime")), lab,
                  "Unix time of the current association (changes = reconnects / band switches)")
            m.add("router_wifi_client_retransmissions_total", num(st.get("RetransCount")), lab, "Retransmissions", "counter")
            m.add("router_wifi_client_failed_retransmissions_total", num(st.get("FailedRetransCount")), lab, "Failed retransmissions", "counter")
            m.add("router_wifi_client_sent_packets_total", num(st.get("PacketsSent")), lab, "Packets sent to the client", "counter")
            m.add("router_wifi_client_received_packets_total", num(st.get("PacketsReceived")), lab, "Packets received from the client", "counter")
    for (band, ssid), n in counts.items():
        m.add("router_wifi_clients", n, {"band": band, "ssid": ssid}, "Active Wi-Fi clients")

    pol = data.get("Device/WiFi/SmartHandoverSettings/Policies")
    if pol:
        pol = pol.get("Policies", pol)
        m.add("router_wifi_band_steering_enabled", 1 if pol.get("EnableBandSteering") else 0, help_="Smart Handover band steering")
        m.add("router_wifi_roaming_enabled", 1 if pol.get("EnableRoaming") else 0, help_="Smart Handover roaming")
        for mac in filter(None, (pol.get("NoSteeringOUIs") or "").split(";")):
            mac = mac.strip().lower()
            m.add("router_wifi_steering_excluded", 1, {"mac": mac, "name": hosts.get(mac, {}).get("name", mac)},
                  "Devices excluded from band steering")

    build_wan(m, data)
    build_optical(m, data)
    build_lan_ports(m, data, hosts)
    if "neighbors" in COLLECT:
        build_neighbors(m, data, radio_channels)
    return m


def counters(m, prefix, stats, lab, what):
    """Bytes / packets / errors / discards of an interface as *_total counters."""
    m.add(f"{prefix}_sent_bytes_total", num(stats.get("BytesSent")), lab, f"Bytes sent ({what})", "counter")
    m.add(f"{prefix}_received_bytes_total", num(stats.get("BytesReceived")), lab, f"Bytes received ({what})", "counter")
    m.add(f"{prefix}_sent_packets_total", num(stats.get("PacketsSent")), lab, f"Packets sent ({what})", "counter")
    m.add(f"{prefix}_received_packets_total", num(stats.get("PacketsReceived")), lab, f"Packets received ({what})", "counter")
    for direction, key in (("sent", "ErrorsSent"), ("received", "ErrorsReceived")):
        m.add(f"{prefix}_errors_total", num(stats.get(key)), dict(lab, direction=direction), f"Errors ({what})", "counter")
    for direction, key in (("sent", "DiscardPacketsSent"), ("received", "DiscardPacketsReceived")):
        m.add(f"{prefix}_discards_total", num(stats.get(key)), dict(lab, direction=direction), f"Discarded packets ({what})", "counter")


def build_wan(m, data):
    ip = data.get(f"Device/IP/Interfaces/Interface[Alias='{WAN_INTERFACE}']")
    if not ip:
        return
    ip = ip.get("Interface", ip)
    m.add("router_wan_up", 1 if ip.get("Status") == "UP" else 0, help_="Internet (WAN IP interface) is up")
    m.add("router_wan_status_age_seconds", num(ip.get("LastChange")),
          help_="Seconds since the WAN interface last changed state (drops to ~0 on every reconnect)")
    addrs = [a.get("IPAddress") for a in ip.get("IPv4Addresses") or [] if a.get("Status") == "ENABLED" and a.get("IPAddress")]
    lower = ip.get("LowerLayers") or ""
    ppp = next((p for p in data.get("Device/PPP/Interfaces") or [] if p.get("Name") == lower), None)
    m.add("router_wan_info", 1, {"ipv4": addrs[0] if addrs else "", "type": (ppp or {}).get("TransportType") or "IP",
                                 "status": (ppp or {}).get("ConnectionStatus") or ip.get("Status") or "",
                                 "last_error": (ppp or {}).get("LastConnectionError") or ""},
          "External address, connection type, PPP status and last PPP error")
    if ppp:
        m.add("router_wan_ppp_connected", 1 if ppp.get("ConnectionStatus") == "CONNECTED" else 0, help_="PPP session is connected")
    counters(m, "router_wan", ip.get("Stats") or {}, {}, "WAN, internet traffic")


def build_optical(m, data):
    ifaces = data.get("Device/Optical/Interfaces") or []
    state = data.get("Device/Optical/G988/GponState")
    if state:
        m.add("router_pon_operational", 1 if state == "OPERATIONAL" else 0, help_="PON registration with the provider's OLT is up")
        m.add("router_pon_state_info", 1, {"state": state}, "PON (ONU) state as reported")
    for o in ifaces:
        lab = {"interface": o.get("Alias", "")}
        m.add("router_optical_up", 1 if o.get("Status") == "UP" else 0, lab, "Optical interface status")
        # Sagemcom reports thousandths: dBm, °C, mA; voltage in microvolts.
        for name, key, div, help_ in (
                ("router_optical_rx_power_dbm", "OpticalSignalLevel", 1000, "Received optical power, dBm (fibre from the provider)"),
                ("router_optical_tx_power_dbm", "TransmitOpticalLevel", 1000, "Transmitted optical power, dBm"),
                ("router_optical_temperature_celsius", "Temperature", 1000, "Optical module temperature"),
                ("router_optical_voltage_volts", "Voltage", 1e6, "Optical module supply voltage"),
                ("router_optical_bias_current_milliamps", "BIASCurrent", 1000, "Laser bias current")):
            v = num(o.get(key))
            m.add(name, None if v is None else v / div, lab, help_)
        alarm = o.get("Alarm") or "NONE"
        m.add("router_optical_alarm", 0 if alarm == "NONE" else 1, dict(lab, alarm=alarm), "Optical module alarm (label = alarm text)")
        counters(m, "router_optical", o.get("Stats") or {}, lab, "optical interface")


def build_lan_ports(m, data, hosts):
    per_port = {}
    for h in hosts.values():
        if h["active"] and h["link"].startswith("PHY"):
            per_port[h["link"]] = per_port.get(h["link"], 0) + 1
    for e in data.get("Device/Ethernet/Interfaces") or []:
        if e.get("Upstream") or (e.get("Role") or "LAN") != "LAN":
            continue  # PHY6 is the unused Ethernet WAN port; the uplink is the fibre
        port = e.get("Alias", "")
        lab = {"port": port}
        up = e.get("Status") == "UP"
        m.add("router_lan_port_up", 1 if up else 0, lab, "LAN port has a link")
        m.add("router_lan_port_speed_mbps", num(e.get("CurrentBitRate")) if up else 0, lab, "LAN port link speed, Mbit/s")
        m.add("router_lan_port_hosts", per_port.get(port, 0), lab, "Active hosts behind the port (from the host table)")
        counters(m, "router_lan_port", e.get("Stats") or {}, lab, "LAN port")


def neighbor_band(value):
    v = (value or "").upper()
    return "2.4GHz" if "2_4" in v or "2.4" in v else "5GHz" if "5" in v else "6GHz" if "6" in v else v


def overlaps(band, channel, ours):
    """Does a neighbor's primary channel fall into our radio's channels?"""
    our_channel, in_use = ours.get(band, (None, set()))
    if channel is None:
        return False
    if band == "2.4GHz":
        return our_channel is not None and abs(channel - our_channel) < 5  # 20 MHz = 4 channel steps on 2.4
    return int(channel) in in_use


def build_neighbors(m, data, radio_channels):
    diag = data.get(NEIGHBOR_XPATH) or {}
    diag = diag.get("NeighboringWiFiDiagnostic", diag)
    scan = load_state("neighbor_scan.json", {})
    m.add("router_wifi_neighbor_scan_timestamp_seconds", scan.get("ts"), help_="Last neighbor scan made by this exporter")
    m.add("router_wifi_neighbor_scan_state", 1, {"state": diag.get("DiagnosticsState") or ""}, "Neighbor scan state on the router")
    best = {}  # the router lists some BSSIDs twice; keep the strongest
    for n in diag.get("Result") or []:
        key = ((n.get("BSSID") or "").lower(), n.get("OperatingFrequencyBand"))
        if key not in best or (num(n.get("SignalStrength")) or -999) > (num(best[key].get("SignalStrength")) or -999):
            best[key] = n
    counts = {}
    for n in best.values():
        band, channel = neighbor_band(n.get("OperatingFrequencyBand")), num(n.get("Channel"))
        over = overlaps(band, channel, radio_channels)
        lab = {"bssid": (n.get("BSSID") or "").lower(), "ssid": n.get("SSID") or "", "band": band,
               "channel": "" if channel is None else str(int(channel)),
               "width": (n.get("OperatingChannelBandwidth") or "").replace("MHZ", ""), "overlaps": "yes" if over else "no"}
        m.add("router_wifi_neighbor_signal_dbm", num(n.get("SignalStrength")), lab,
              "Neighbor access point from the last scan, signal dBm; overlaps = on our radio's channels")
        key = (band, lab["channel"])
        counts[key] = counts.get(key, 0) + 1
        if over:
            counts[(band, "ours")] = counts.get((band, "ours"), 0) + 1
    for (band, channel), n in counts.items():
        if channel == "ours":
            m.add("router_wifi_neighbors_overlapping", n, {"band": band}, "Neighbor access points on our radio's channels")
        else:
            m.add("router_wifi_neighbors", n, {"band": band, "channel": channel}, "Neighbor access points per channel (last scan)")
    for band in radio_channels:
        if (band, "ours") not in counts and diag.get("Result") is not None:
            m.add("router_wifi_neighbors_overlapping", 0, {"band": band}, "Neighbor access points on our radio's channels")


class Poller:
    def __init__(self):
        self.session = None
        self.snapshot = ""
        self.last_ok = 0.0
        self.errors = 0
        self.duration = 0.0
        self.lock = threading.Lock()

    def poll_once(self):
        start = time.time()
        try:
            if self.session is None:
                user, password = read_credentials(CREDENTIALS_FILE)
                self.session = RouterSession(ROUTER_URL, user, password)
                self.session.login()
            try:
                data = self.session.get_many(XPATHS)
            except Exception:
                self.session.login()  # session expired or router rebooted: one fresh login, then give up
                data = self.session.get_many(XPATHS)
            body = build(data).render()
            with self.lock:
                self.snapshot, self.last_ok = body, time.time()
        except Exception as e:
            self.session = None
            with self.lock:
                self.errors += 1
            log(f"poll failed: {type(e).__name__}: {e}")
        finally:
            self.duration = time.time() - start

    def scan_due(self):
        """Nightly neighbor scan: once a day, within an hour after neighbor_scan_at (local time)."""
        if not NEIGHBOR_SCAN_AT or "neighbors" not in COLLECT or self.session is None:
            return False
        try:
            hh, mm = (int(x) for x in NEIGHBOR_SCAN_AT.split(":"))
        except ValueError:
            return False
        now = time.time()
        lt = time.localtime(now)
        target = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, hh, mm, 0, 0, 0, -1))
        last = load_state("neighbor_scan.json", {}).get("ts", 0)
        return target <= now < target + 3600 and last < target

    def run(self):
        while True:
            if self.scan_due():
                try:
                    neighbor_scan(self.session)
                except Exception as e:
                    save_state("neighbor_scan.json", {"ts": int(time.time()), "state": f"failed: {e}"})
                    log(f"neighbor scan failed: {type(e).__name__}: {e}")
            self.poll_once()
            time.sleep(POLL_SECONDS)

    def metrics(self):
        with self.lock:
            fresh = self.last_ok and time.time() - self.last_ok < 3 * POLL_SECONDS
            head = (
                "# HELP router_up 1 if the last poll of the router API succeeded recently\n# TYPE router_up gauge\n"
                f"router_up {1 if fresh else 0}\n"
                "# HELP router_poll_duration_seconds Duration of the last poll\n# TYPE router_poll_duration_seconds gauge\n"
                f"router_poll_duration_seconds {self.duration:.3f}\n"
                "# HELP router_last_success_timestamp_seconds Time of the last successful poll\n"
                "# TYPE router_last_success_timestamp_seconds gauge\n"
                f"router_last_success_timestamp_seconds {self.last_ok:.0f}\n"
                "# HELP router_poll_errors_total Failed polls since start\n# TYPE router_poll_errors_total counter\n"
                f"router_poll_errors_total {self.errors}\n"
                "# HELP router_poll_interval_seconds Configured poll interval (POLL_SECONDS)\n"
                "# TYPE router_poll_interval_seconds gauge\n"
                f"router_poll_interval_seconds {POLL_SECONDS}\n"
            )
            return head + (self.snapshot if fresh else ""), bool(fresh)


POLLER = Poller()


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith("/metrics"):
            body, _ = POLLER.metrics()
            self._send(200, body, "text/plain; version=0.0.4; charset=utf-8")
        elif self.path.startswith("/health"):
            _, fresh = POLLER.metrics()
            self._send(200 if fresh else 503, "ok\n" if fresh else "router not polled recently\n", "text/plain")
        else:
            self._send(404, "see /metrics\n", "text/plain")

    def _send(self, code, body, ctype):
        data = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


def scan_command():
    """`sagemcom_router_exporter.py scan`: one neighbor scan now, print what the router heard."""
    user, password = read_credentials(CREDENTIALS_FILE)
    session = RouterSession(ROUTER_URL, user, password)
    session.login()
    try:
        state = neighbor_scan(session)
        radios = session.get_many(["Device/WiFi/Radios", NEIGHBOR_XPATH])
    finally:
        session.logout()
    ours = {band_of(r): (num(r.get("Channel")), {int(c) for c in re.findall(r"\d+", r.get("ChannelsInUse") or "")})
            for r in radios["Device/WiFi/Radios"]}
    diag = radios[NEIGHBOR_XPATH]
    rows = diag.get("NeighboringWiFiDiagnostic", diag).get("Result") or []
    print(f"scan {state}, {len(rows)} access points; ours: " +
          ", ".join(f"{b} ch {int(c or 0)} ({','.join(map(str, sorted(u)))})" for b, (c, u) in sorted(ours.items())))
    for n in sorted(rows, key=lambda n: (neighbor_band(n.get("OperatingFrequencyBand")), num(n.get("Channel")) or 0,
                                         -(num(n.get("SignalStrength")) or -200))):
        band, ch = neighbor_band(n.get("OperatingFrequencyBand")), num(n.get("Channel"))
        print(f"{band:7} ch {int(ch or 0):3}  {n.get('SignalStrength'):>4} dBm  {'OURS ' if overlaps(band, ch, ours) else '     '}"
              f"{n.get('BSSID', ''):17}  {n.get('SSID') or '(hidden)'}")
    return 0 if state == "COMPLETED" else 1


if __name__ == "__main__":
    if not ROUTER_URL:
        sys.exit("ROUTER_URL is not set, for example ROUTER_URL=http://192.168.1.1")
    if sys.argv[1:] == ["scan"]:
        sys.exit(scan_command())
    log(f"router exporter: {ROUTER_URL}, poll every {POLL_SECONDS}s, blocks {COLLECT}, "
        f"neighbor scan {NEIGHBOR_SCAN_AT or 'manual only'}, listening on {LISTEN_ADDRESS}:{PORT}")
    threading.Thread(target=POLLER.run, daemon=True).start()
    ThreadingHTTPServer((LISTEN_ADDRESS, PORT), Handler).serve_forever()
