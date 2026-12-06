#!/usr/bin/env python3
"""Prometheus exporter for a TP-Link Deco mesh (tested: Deco X10, firmware 1.4.0 and 1.5.0), read-only.

Every POLL_SECONDS it reads, through the Deco local web API (the one the Deco web page uses), the
mesh nodes (role, online, backhaul signal), the master's CPU/memory, Wi-Fi channels and the client
list of every node (band, online, current speed), and serves the last snapshot on /metrics.
Works with the Deco in router or access-point mode. Standard library only (AES is implemented
below), so it runs on plain python:alpine.

API: https://<deco>/cgi-bin/luci/;stok=<token>/<path>. Every request body is AES-128-CBC encrypted
JSON (key and IV are random digits chosen by the client), signed with RSA (key from
login?form=auth). Login sends the password RSA-encrypted (key from login?form=keys); the password is
the owner's TP-Link ID password. Only the master Deco returns the whole mesh and all clients, so the
exporter tries the configured addresses and keeps the session of the one that is master. The Deco
is slow (2-6 s per request, ~20 s per poll), so do not poll more often than every minute.

Settings: environment variables (see README.md): DECO_HOSTS (IPs of the Deco units, any order),
PORT (9872), LISTEN_ADDRESS, POLL_SECONDS (120), HOST_NAMES (ip=name pairs to name clients;
otherwise the name the Deco app shows), and the password: DECO_PASSWORD, or CREDENTIALS_FILE with a
DECO_PASSWORD=... line (parsed literally, re-read before every poll). Each may also come from a JSON
file named by CONFIG_FILE (keys in lower case: deco_hosts, port, ...); the environment wins.
"""
import base64
import hashlib
import http.client
import json
import os
import random
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


# --- AES-128-CBC with PKCS#7 ------------------------------------------------------------------
def _aes_tables():
    sbox, inv = [0] * 256, [0] * 256
    p = q = 1
    while True:  # walk GF(2^8) with generator 3 and its inverse
        p = p ^ ((p << 1) & 0xFF) ^ (0x1B if p & 0x80 else 0)
        q ^= q << 1
        q ^= q << 2
        q ^= q << 4
        q &= 0xFF
        if q & 0x80:
            q ^= 0x09
        x = q ^ ((q << 1 | q >> 7) & 0xFF) ^ ((q << 2 | q >> 6) & 0xFF) ^ ((q << 3 | q >> 5) & 0xFF) ^ ((q << 4 | q >> 4) & 0xFF)
        sbox[p] = x ^ 0x63
        if p == 1:
            break
    sbox[0] = 0x63
    for i, v in enumerate(sbox):
        inv[v] = i
    return sbox, inv


_SBOX, _INV_SBOX = _aes_tables()


def _xt(a):
    return ((a << 1) ^ 0x1B) & 0xFF if a & 0x80 else a << 1


def _mul(a, b):
    r = 0
    while b:
        if b & 1:
            r ^= a
        a, b = _xt(a), b >> 1
    return r


_M9, _M11, _M13, _M14 = ([_mul(i, k) for i in range(256)] for k in (9, 11, 13, 14))


def _expand(key):
    w = [list(key[i:i + 4]) for i in range(0, 16, 4)]
    rcon = 1
    for i in range(4, 44):
        t = list(w[i - 1])
        if i % 4 == 0:
            t = [_SBOX[b] for b in t[1:] + t[:1]]
            t[0] ^= rcon
            rcon = _xt(rcon)
        w.append([a ^ b for a, b in zip(w[i - 4], t)])
    return [sum(w[r * 4:r * 4 + 4], []) for r in range(11)]


def _enc_block(s, rk):
    s = [a ^ b for a, b in zip(s, rk[0])]
    for r in range(1, 11):
        s = [_SBOX[b] for b in s]
        s = [s[(i + 4 * (i % 4)) % 16] for i in range(16)]  # ShiftRows, column-major state
        if r < 10:
            m = []
            for c in range(4):
                a0, a1, a2, a3 = s[4 * c:4 * c + 4]
                m += [_xt(a0) ^ _xt(a1) ^ a1 ^ a2 ^ a3, a0 ^ _xt(a1) ^ _xt(a2) ^ a2 ^ a3,
                      a0 ^ a1 ^ _xt(a2) ^ _xt(a3) ^ a3, _xt(a0) ^ a0 ^ a1 ^ a2 ^ _xt(a3)]
            s = m
        s = [a ^ b for a, b in zip(s, rk[r])]
    return s


def _dec_block(s, rk):
    s = [a ^ b for a, b in zip(s, rk[10])]
    for r in range(9, -1, -1):
        s = [s[(i - 4 * (i % 4)) % 16] for i in range(16)]  # InvShiftRows
        s = [_INV_SBOX[b] for b in s]
        s = [a ^ b for a, b in zip(s, rk[r])]
        if r > 0:
            m = []
            for c in range(4):
                a0, a1, a2, a3 = s[4 * c:4 * c + 4]
                m += [_M14[a0] ^ _M11[a1] ^ _M13[a2] ^ _M9[a3], _M9[a0] ^ _M14[a1] ^ _M11[a2] ^ _M13[a3],
                      _M13[a0] ^ _M9[a1] ^ _M14[a2] ^ _M11[a3], _M11[a0] ^ _M13[a1] ^ _M9[a2] ^ _M14[a3]]
            s = m
    return s


def aes_cbc_encrypt(key, iv, data):
    rk, prev, out = _expand(key), list(iv), bytearray()
    pad = 16 - len(data) % 16
    data = data + bytes([pad]) * pad
    for i in range(0, len(data), 16):
        prev = _enc_block([a ^ b for a, b in zip(data[i:i + 16], prev)], rk)
        out += bytes(prev)
    return bytes(out)


def aes_cbc_decrypt(key, iv, data):
    rk, prev, out = _expand(key), list(iv), bytearray()
    for i in range(0, len(data), 16):
        block = list(data[i:i + 16])
        out += bytes(a ^ b for a, b in zip(_dec_block(block, rk), prev))
        prev = block
    return bytes(out[:-out[-1]]) if out and 1 <= out[-1] <= 16 else bytes(out)


def rsa_pkcs1_hex(n_hex, e_hex, data):
    """RSA PKCS#1 v1.5 encryption, chunked to the key size, hex output (what the Deco web page does)."""
    n, e = int(n_hex, 16), int(e_hex, 16)
    k = (n.bit_length() + 7) // 8
    out = ""
    for i in range(0, len(data), k - 11):
        chunk = data[i:i + k - 11]
        ps = bytes(random.randint(1, 255) for _ in range(k - 3 - len(chunk)))
        out += format(pow(int.from_bytes(b"\x00\x02" + ps + b"\x00" + chunk, "big"), e, n), "0%dx" % (k * 2))
    return out


# --- API --------------------------------------------------------------------------------------
class DecoError(RuntimeError):
    pass


def _transient(e):
    """Network hiccups seen on a busy Deco: timeouts, dropped / half-sent replies. Not HTTP error codes."""
    if isinstance(e, urllib.error.HTTPError):
        return False
    if isinstance(e, urllib.error.URLError):
        e = e.reason
    return isinstance(e, (TimeoutError, ConnectionError, http.client.HTTPException))


class DecoSession:
    def __init__(self, host, password, scheme="https", timeout=30):
        # a busy master answers single requests in up to ~16 s (median ~3 s), hence the generous timeout
        self.host, self.password, self.timeout = host, password, timeout
        # The API has moved between schemes across firmware updates (1.5.0: plain HTTP only, 443 closed;
        # later back to HTTPS, HTTP answering 307), so login() follows it to the other one.
        self.scheme = scheme
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE  # self-signed certificate on every Deco
        self.opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=ctx),
                                                  urllib.request.HTTPCookieProcessor())
        self.key = "".join(random.choice("0123456789") for _ in range(16))
        self.iv = "".join(random.choice("0123456789") for _ in range(16))
        self.stok = None
        self.hash = hashlib.md5(("admin" + password).encode()).hexdigest()

    def _post(self, url, body):
        req = urllib.request.Request(url, data=body.encode(), headers={"Content-Type": "application/json"})
        with self.opener.open(req, timeout=self.timeout) as r:
            return json.loads(r.read().decode())

    @property
    def base(self):
        return f"{self.scheme}://{self.host}/cgi-bin/luci/;stok="

    def _moved(self, e):
        """The other scheme, if `e` says the API is served there: port refused, or a redirect to it."""
        other = "http" if self.scheme == "https" else "https"
        if isinstance(e, urllib.error.HTTPError):  # urllib does not follow redirects of a POST
            location = (e.headers or {}).get("Location") or ""
            return other if e.code in (301, 302, 303, 307, 308) and location.startswith(other + "://") else None
        if isinstance(e, urllib.error.URLError) and isinstance(e.reason, ConnectionRefusedError):
            return other
        return None

    def login(self):
        try:
            pw_key = self._post(self.base + "/login?form=keys", '{"operation":"read"}')["result"]["password"]
        except urllib.error.URLError as e:
            other = self._moved(e)
            if not other:
                raise
            log(f"deco {self.host}: API moved from {self.scheme} to {other}")
            self.scheme = other
            pw_key = self._post(self.base + "/login?form=keys", '{"operation":"read"}')["result"]["password"]
        auth = self._post(self.base + "/login?form=auth", '{"operation":"read"}')["result"]
        self.sign_n, self.sign_e = auth["key"][0], auth["key"][1]
        self.seq = int(auth["seq"])
        self.stok = None
        reply = self.request("/login?form=login", {"params": {
            "password": rsa_pkcs1_hex(pw_key[0], pw_key[1], self.password.encode())}, "operation": "login"})
        self.stok = reply["stok"]

    def request(self, path, payload):
        data = base64.b64encode(aes_cbc_encrypt(self.key.encode(), self.iv.encode(), json.dumps(payload).encode())).decode()
        seq = self.seq + len(data)
        sign_text = f"h={self.hash}&s={seq}" if self.stok else f"k={self.key}&i={self.iv}&h={self.hash}&s={seq}"
        sign = rsa_pkcs1_hex(self.sign_n, self.sign_e, sign_text.encode())
        body = "sign=" + sign + "&data=" + urllib.parse.quote(data, safe="")
        url = self.base + (self.stok or "") + path
        try:
            raw = self._post(url, body)
        except Exception as e:
            if not _transient(e) or payload.get("operation") != "read":
                raise
            log(f"deco {self.host} {path.split('?')[-1]}: {type(e).__name__}: {e}, retrying once")
            try:
                raw = self._post(url, body)  # reads are idempotent: one retry before the session is dropped
            except Exception as e2:
                if not _transient(e2):
                    raise
                raise DecoError(f"deco {self.host} {path.split('?')[-1]}: {type(e2).__name__}: {e2} (twice)") from e2
        if "data" in raw:
            raw = json.loads(aes_cbc_decrypt(self.key.encode(), self.iv.encode(), base64.b64decode(raw["data"])).decode())
        if raw.get("error_code") not in (0, "0"):
            raise DecoError(f"deco {self.host}{path.split('?')[0]}: error {raw.get('error_code')} {raw.get('msg', '')}".strip())
        return raw.get("result") or {}

    def read(self, path, params=None):
        payload = {"operation": "read"}
        if params:
            payload["params"] = params
        return self.request(path, payload)

    def logout(self):
        try:
            self.request("/admin/system?form=logout", {"operation": "logout"})
        except Exception:
            pass



def _b64(s):
    try:
        return base64.b64decode(s).decode("utf-8") if s else ""
    except Exception:
        return s or ""


class DecoClient:
    """Finds the master Deco among `hosts`, keeps its session, re-logins once on error."""

    def __init__(self, hosts, password):
        self.hosts, self.password, self.session, self.master = list(hosts), password, None, None
        self.schemes = {}  # host -> "https" / "http" that worked last time

    def _connect(self):
        errors = []
        hosts = ([self.master] if self.master else []) + [h for h in self.hosts if h != self.master]  # last master first
        for host in hosts:
            try:
                s = DecoSession(host, self.password, self.schemes.get(host, "https"))
                s.login()
                self.schemes[host] = s.scheme
                devices = s.read("/admin/device?form=device_list").get("device_list") or []
                if any(d.get("role") == "master" and d.get("device_ip") == host for d in devices):
                    self.session, self.master = s, host
                    return
                s.logout()
            except Exception as e:
                errors.append(f"{host}: {type(e).__name__}: {e}")
        raise DecoError("no master Deco among " + ", ".join(self.hosts) + ("; " + "; ".join(errors) if errors else ""))

    def collect(self):
        for attempt in (0, 1):
            try:
                if self.session is None:
                    self._connect()
                return self._collect()
            except Exception:
                self.session = None
                if attempt:
                    raise

    def _collect(self):
        s = self.session
        devices = s.read("/admin/device?form=device_list").get("device_list") or []
        perf = s.read("/admin/network?form=performance")
        wlan = s.read("/admin/wireless?form=wlan")
        radios = {}
        for band, cfg in wlan.items():  # keep channel / width only; the reply also holds Wi-Fi passwords
            host = (cfg or {}).get("host") if isinstance(cfg, dict) else None
            if host:
                radios[band] = {"channel": host.get("channel"), "width": host.get("channel_width"),
                                "enable": bool(host.get("enable")),
                                "backhaul_channel": ((cfg.get("backhaul") or {}).get("channel"))}
        clients, seen = [], set()
        for d in devices:  # per-Deco lists tell which Deco each client sits on
            mac = d.get("mac")
            if not mac:
                continue
            for c in s.read("/admin/client?form=client_list", {"device_mac": mac}).get("client_list") or []:
                c = dict(c, deco_mac=mac, name=_b64(c.get("name")))
                seen.add(c.get("mac"))
                clients.append(c)
        for c in s.read("/admin/client?form=client_list", {"device_mac": "default"}).get("client_list") or []:
            if c.get("mac") not in seen:
                clients.append(dict(c, deco_mac="", name=_b64(c.get("name"))))
        for d in devices:
            d["nickname"] = _b64(d.get("custom_nickname")) or d.get("nickname") or d.get("mac")
        return {"devices": devices, "performance": perf, "radios": radios, "clients": clients}


# --- Exporter -----------------------------------------------------------------------------------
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


DECO_HOSTS = as_list(setting("DECO_HOSTS", "deco_hosts", []))
PORT = int(setting("PORT", "port", 9872))
LISTEN_ADDRESS = setting("LISTEN_ADDRESS", "listen_address", "0.0.0.0")
POLL_SECONDS = max(60, int(setting("POLL_SECONDS", "poll_seconds", 120)))
HOST_NAMES = as_names(setting("HOST_NAMES", "host_names", {}))
CREDENTIALS_FILE = setting("CREDENTIALS_FILE", "credentials_file", "")
BANDS = {"band2_4": "2.4GHz", "band5": "5GHz", "band5_1": "5GHz", "band5_2": "5GHz-2", "band6": "6GHz"}


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


def read_password(path=None):
    """DECO_PASSWORD from the KEY=VALUE file `path`, or from the environment without one."""
    if not path:
        v = os.environ.get("DECO_PASSWORD", "")
        if v and v != "<no value>":
            return v
        raise RuntimeError("DECO_PASSWORD is missing in the environment")
    with open(path, encoding="utf-8") as f:
        for line in f:
            k, sep, v = line.rstrip("\r\n").partition("=")
            if sep and k.strip() == "DECO_PASSWORD" and v and v != "<no value>":
                return v
    raise RuntimeError("DECO_PASSWORD is missing in " + path)


def norm_mac(mac):
    return (mac or "").replace("-", ":").lower()


def num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def esc(v):
    return str(v).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


class Metrics:
    def __init__(self):
        self.lines, self.meta, self.seen = [], {}, set()

    def add(self, name, value, labels=None, help_="", type_="gauge"):
        if value is None:
            return
        self.meta.setdefault(name, (help_, type_))
        lab = ",".join(f'{k}="{esc(v)}"' for k, v in (labels or {}).items())
        if (name, lab) in self.seen:
            return  # a duplicate series would make Prometheus reject the whole scrape
        self.seen.add((name, lab))
        v = float(value)
        self.lines.append((name, f"{name}{{{lab}}} {int(v) if v.is_integer() else repr(v)}" if lab else
                           f"{name} {int(v) if v.is_integer() else repr(v)}"))

    def render(self):
        out, seen = [], set()
        for name, line in sorted(self.lines, key=lambda x: x[0]):
            if name not in seen:
                seen.add(name)
                h, t = self.meta[name]
                out += [f"# HELP {name} {h}", f"# TYPE {name} {t}"]
            out.append(line)
        return "\n".join(out) + "\n"


def width_mhz(value):
    digits = "".join(ch for ch in str(value or "") if ch.isdigit())
    return int(digits) if digits else None


def build(data):
    m = Metrics()
    nodes = {}
    for d in data["devices"]:
        mac, name = norm_mac(d.get("mac")), d["nickname"]
        nodes[d.get("mac")] = name
        lab = {"deco": name, "mac": mac}
        m.add("deco_info", 1, dict(lab, ip=d.get("device_ip", ""), model=d.get("device_model", ""),
                                   firmware=d.get("software_ver", ""), hardware=d.get("hardware_ver", ""),
                                   role=d.get("role", "")), "Deco unit: model, firmware, role (master/slave)")
        m.add("deco_online", 1 if d.get("inet_status") == "online" else 0, lab, "Deco reports internet access")
        m.add("deco_mesh_connected", 1 if d.get("group_status") == "connected" else 0, lab, "Deco is connected to the mesh")
        if d.get("role") != "master":
            for band, level in (d.get("signal_level") or {}).items():
                m.add("deco_backhaul_signal_level", num(level), dict(lab, band=BANDS.get(band, band)),
                      "Backhaul signal to the parent Deco as in the app (0-3, higher is better)")
            m.add("deco_backhaul_info", 1, dict(lab, connection=",".join(BANDS.get(c, c) for c in d.get("connection_type") or []) or "wired"),
                  "Backhaul links of a satellite Deco (Wi-Fi bands or wired)")
    perf = data.get("performance") or {}
    master = next((d["nickname"] for d in data["devices"] if d.get("role") == "master"), "")
    m.add("deco_cpu_usage_ratio", num(perf.get("cpu_usage")), {"deco": master}, "Master Deco CPU usage (0-1)")
    m.add("deco_memory_usage_ratio", num(perf.get("mem_usage")), {"deco": master}, "Master Deco memory usage (0-1)")
    for band, r in (data.get("radios") or {}).items():
        if band not in BANDS:
            continue
        lab = {"band": BANDS[band]}
        m.add("deco_wifi_enabled", 1 if r.get("enable") else 0, lab, "Wi-Fi band enabled")
        if r.get("enable"):
            m.add("deco_wifi_channel", num(r.get("channel")), lab, "Wi-Fi channel")
            m.add("deco_wifi_bandwidth_mhz", width_mhz(r.get("width")), lab, "Wi-Fi channel width, MHz")
    counts = {}
    for c in data["clients"]:
        mac = norm_mac(c.get("mac"))
        ip = c.get("ip") or ""
        band = "wired" if c.get("wire_type") == "wired" else BANDS.get(c.get("connection_type"), c.get("connection_type") or "")
        deco = nodes.get(c.get("deco_mac"), "")
        lab = {"mac": mac, "name": HOST_NAMES.get(ip) or c.get("name") or ip or mac, "ip": ip, "deco": deco, "band": band,
               "type": c.get("client_type") or ""}
        online = bool(c.get("online"))
        m.add("deco_client_online", 1 if online else 0, lab, "Client in the Deco client list (1 = online); deco/band = where it is connected")
        # The Deco reports kbit/s (checked against a 14 MB/s transfer).
        m.add("deco_client_down_bits_per_second", (num(c.get("down_speed")) or 0) * 1000, lab, "Current speed to the client")
        m.add("deco_client_up_bits_per_second", (num(c.get("up_speed")) or 0) * 1000, lab, "Current speed from the client")
        if online:
            counts[(deco, band)] = counts.get((deco, band), 0) + 1
    for (deco, band), n in counts.items():
        m.add("deco_clients", n, {"deco": deco, "band": band}, "Online clients per Deco and band")
    return m


class Poller:
    def __init__(self):
        self.client = None
        self.snapshot, self.last_ok, self.errors, self.duration = "", 0.0, 0, 0.0
        self.lock = threading.Lock()

    def poll_once(self):
        start = time.time()
        try:
            password = read_password(CREDENTIALS_FILE)
            if self.client is None:
                self.client = DecoClient(DECO_HOSTS, password)
            elif password != self.client.password:  # the credentials file was rewritten
                self.client.password, self.client.session = password, None
            body = build(self.client.collect()).render()
            with self.lock:
                self.snapshot, self.last_ok = body, time.time()
        except Exception as e:
            if self.client is not None:
                self.client.session = None  # log in again (and find the master) next time
            with self.lock:
                self.errors += 1
            log(f"poll failed: {type(e).__name__}: {e}")
        finally:
            self.duration = time.time() - start

    def run(self):
        while True:
            self.poll_once()
            time.sleep(max(5, POLL_SECONDS - self.duration))

    def metrics(self):
        with self.lock:
            fresh = bool(self.last_ok) and time.time() - self.last_ok < 3 * POLL_SECONDS
            head = (
                "# HELP deco_up 1 if the Deco API was polled successfully recently\n# TYPE deco_up gauge\n"
                f"deco_up {1 if fresh else 0}\n"
                "# HELP deco_poll_duration_seconds Duration of the last poll\n# TYPE deco_poll_duration_seconds gauge\n"
                f"deco_poll_duration_seconds {self.duration:.3f}\n"
                "# HELP deco_last_success_timestamp_seconds Time of the last successful poll\n"
                "# TYPE deco_last_success_timestamp_seconds gauge\n"
                f"deco_last_success_timestamp_seconds {self.last_ok:.0f}\n"
                "# HELP deco_poll_errors_total Failed polls since start\n# TYPE deco_poll_errors_total counter\n"
                f"deco_poll_errors_total {self.errors}\n"
                "# HELP deco_poll_interval_seconds Configured poll interval\n# TYPE deco_poll_interval_seconds gauge\n"
                f"deco_poll_interval_seconds {POLL_SECONDS}\n")
            return head + (self.snapshot if fresh else ""), fresh


POLLER = Poller()


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith("/metrics"):
            self._send(200, POLLER.metrics()[0], "text/plain; version=0.0.4; charset=utf-8")
        elif self.path.startswith("/health"):
            fresh = POLLER.metrics()[1]
            self._send(200 if fresh else 503, "ok\n" if fresh else "deco not polled recently\n", "text/plain")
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


if __name__ == "__main__":
    if not DECO_HOSTS:
        raise SystemExit("DECO_HOSTS is not set, for example DECO_HOSTS=192.168.68.1,192.168.68.2")
    log(f"deco exporter: hosts {DECO_HOSTS}, poll every {POLL_SECONDS}s, listening on {LISTEN_ADDRESS}:{PORT}")
    threading.Thread(target=POLLER.run, daemon=True).start()
    ThreadingHTTPServer((LISTEN_ADDRESS, PORT), Handler).serve_forever()
