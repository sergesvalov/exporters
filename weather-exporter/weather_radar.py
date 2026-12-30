"""The two rain radars of Cyprus: news of the brokers, a small reader of HDF5, where the rain goes and when it comes."""
import base64
import gzip
import json
import math
import os
import re
import select
import socket
import ssl
import struct
import sys
import threading
import time
import urllib.parse
import urllib.request
import zlib
from array import array
from datetime import datetime, timezone

from weather_common import (
    DATA_DIR, DAY, FORECAST_URL, HOSTS, MAX_BODY, Metrics, REQUEST_TIMEOUT, RETRY_SECONDS, TAUGHT, __version__, http_get, kilometres, log, number,
    short_enough)


# --- Rain radar ------------------------------------------------------------------------------
# Two radars of the Department of Meteorology of Cyprus, open data of the WMO (WIS2), "experimental". The names of new files come
# from the public MQTT brokers of the WMO; of a file of 30-50 MB only one sweep is read, about half a megabyte.
RADARS = {"PFO": {"latitude": 34.77085, "longitude": 32.54716}, "LCA": {"latitude": 34.93654, "longitude": 33.56654}}
RADAR_HOST = "agromet.dom.org.cy"
RADAR_URL = f"https://{RADAR_HOST}/uploads/radars/{{}}"
RADAR_FILE = re.compile(r"LONGRANGE_(" + "|".join(RADARS) + r")_(\d{14})_\d+\.h5")
RADAR_BROKERS = ("globalbroker.meteo.fr", "globalbroker.inmet.gov.br", "wis2globalbroker.nws.noaa.gov")
RADAR_TOPICS = [f"{k}/a/wis2/cy-dom/data/core/weather/experimental/surface-based-observations/radar" for k in ("cache", "origin")]
RADAR_SWEEP = "scan1"  # 1.4 degrees: above the hills and the interference of the lowest sweep, 1-3 km high where it matters
RADAR_BLOCK = 1 << 16  # bytes read at once
RADAR_REACH = 120  # km around the radar
RADAR_EDGE = 10  # km: a place nearer to the edge than that is not covered; rain comes from the west and is seen before
RADAR_SILENT = 2400  # seconds: with an older picture of the nearest radar the other one is asked, if it covers the place
RADAR_CELL = 2  # km
RADAR_SIDE = 2 * RADAR_REACH // RADAR_CELL  # cells
RADAR_WET = 20  # dBZ, about half a millimetre an hour
RADAR_FEW = 15  # wet cells: fewer are no rain to follow
RADAR_QUIET_SECONDS = 900  # without rain around one picture in this time is enough
RADAR_RETRIES = (45, 60, 90, 120, 180)  # seconds: a picture is announced before its file is in place
RADAR_LATE = 3600  # an older picture says nothing about now
RADAR_AHEAD = 90  # minutes
RADAR_AIM = (3, 0.2)  # km around the point where rain counts, and how much more for every km it still has to go
RADAR_TURN = 45  # degrees: a motion seen in the pictures that differs more from the wind aloft is a mistake
RADAR_WIND_SECONDS = 3 * 3600
RADAR_WIND_LEVEL = 700  # hPa, about 3 km: this wind carries the showers
RADAR_FASTEST = 110  # km/h
RADAR_ALIKE = 0.35  # share of the rain that must be found again in the next picture
RADAR_KEEP_DAYS = 730  # nobody else keeps the pictures of Cyprus: two winters to try another way of reckoning on, about 100 MB a year
RADAR_PROMISE = 30  # minutes from the picture: a warning is given when the rain is nearer. With 45 a third of the warnings was right, with 30 a half, and as many rains were caught
RADAR_END_REACH = 80  # km from the radar: farther the picture is too coarse to tell where a rain ends
RADAR_END_QUIET = 30  # minutes without rain that make an end: a shorter gap is only a pause
RADAR_END_CASES, RADAR_END_RIGHT = 20, 0.6  # after so many promises of an end at least this share must have come true, otherwise none is given
RADAR_RULES = [(early, close) for close in (15, 10, 20) for early in (0, 10, 20)]  # minutes the rain is expected sooner; km: a farther rain is no reason for a warning yet


class Hdf5:
    """Just enough of HDF5 (superblock 0, old groups, one gzip chunk) for the radar files. `read(offset, size)` gives the bytes."""

    def __init__(self, read):
        self.read = read
        head = read(0, 96)
        if head[:9] != b"\x89HDF\r\n\x1a\n\0" or head[13:15] != b"\x08\x08":
            raise ValueError("another kind of HDF5")
        self.root = struct.unpack_from("<Q", head, 64)[0]

    def messages(self, address):
        """[(type, body)] of an object header."""
        version, _, _, _, size = struct.unpack("<BBHII", self.read(address, 12))
        if version != 1:
            raise ValueError("another kind of HDF5 object")
        out, blocks = [], [(address + 16, size)]
        while blocks and len(out) < 1000:
            data, at = self.read(*blocks.pop(0)), 0
            while at + 8 <= len(data):
                kind, length = struct.unpack_from("<HH", data, at)
                body = data[at + 8:at + 8 + length]
                if kind == 0x10:
                    blocks.append(struct.unpack_from("<QQ", body))
                out.append((kind, body))
                at += 8 + length
        return out

    def message(self, address, kind):
        found = [body for k, body in self.messages(address) if k == kind]
        if not found:
            raise ValueError(f"no message {kind} in the HDF5 object")
        return found[0]

    def leaves(self, tree, key):
        """Addresses under a B-tree whose keys take `key` bytes."""
        signature, _, level, count = struct.unpack("<4sBBH", self.read(tree, 8))
        if signature != b"TREE" or level > 8:
            raise ValueError("broken HDF5 tree")
        data = self.read(tree + 24, count * (key + 8))
        children = [struct.unpack_from("<Q", data, i * (key + 8) + key)[0] for i in range(count)]
        return [x for c in children for x in self.leaves(c, key)] if level else children

    def find(self, path):
        """Address of the object header."""
        address = self.root
        for name in path.split("/"):
            tree, heap = struct.unpack_from("<QQ", self.message(address, 0x11))
            names = struct.unpack("<Q", self.read(heap + 24, 8))[0]
            for leaf in self.leaves(tree, 8):
                count = struct.unpack("<H", self.read(leaf + 6, 2))[0]
                data = self.read(leaf + 8, count * 40)
                found = [h for n, h in (struct.unpack_from("<QQ", data, i * 40) for i in range(count))
                         if self.read(names + n, len(name) + 1) == name.encode() + b"\0"]
                if found:
                    address = found[0]
                    break
            else:
                raise ValueError(f"no {path} in the file")
        return address

    def attributes(self, address, wanted):
        """Numbers and texts with these names; other kinds are left out."""
        out = {}
        for kind, body in self.messages(address):
            if kind != 0x0C:
                continue
            version, _, *sizes = struct.unpack_from("<BBHHH", body)
            at, parts = 9 if version == 3 else 8, []
            for size in sizes:
                parts.append(body[at:at + size])
                at += -(-size // 8) * 8 if version == 1 else size
            name = parts[0].rstrip(b"\0").decode()
            if name not in wanted:
                continue
            kind, size = parts[1][0] & 15, struct.unpack_from("<I", parts[1], 4)[0]
            value = body[at:at + size]
            code = {(0, 1): "<B", (0, 2): "<H", (0, 4): "<I", (0, 8): "<Q", (1, 4): "<f", (1, 8): "<d"}.get((kind, size))
            if code and len(value) == size:
                out[name] = struct.unpack(code, value)[0]
            elif kind == 9 and size == 16:
                out[name] = self.text(*struct.unpack("<IQI", value))
        return out

    def text(self, length, heap, index):
        """A text of variable length: they are kept apart, in a "global heap"."""
        head = self.read(heap, 16)
        size = struct.unpack_from("<Q", head, 8)[0]
        if head[:4] != b"GCOL" or size > 1 << 16:
            raise ValueError("broken HDF5 heap")
        data, at = self.read(heap, size), 16
        while at + 16 <= size:
            number, _, _, room = struct.unpack_from("<HHIQ", data, at)
            if number == index:
                return data[at + 16:at + 16 + length].rstrip(b"\0").decode("utf-8", "replace")
            if not number:
                break
            at += 16 + -(-room // 8) * 8
        return ""

    def data(self, address):
        """The bytes of a dataset kept in one gzip chunk, as the radar files have them."""
        layout, filters = self.message(address, 0x08), self.message(address, 0x0B)
        if layout[:2] != b"\x03\x02" or filters[1] != 1 or struct.unpack_from("<H", filters, 8 if filters[0] == 1 else 2)[0] != 1:
            raise ValueError("another layout of HDF5 data")
        tree = struct.unpack_from("<Q", layout, 3)[0]
        key = 8 + 8 * layout[2]
        chunks = self.leaves(tree, key)
        if len(chunks) != 1:
            raise ValueError("HDF5 data in several chunks")
        packed = zlib.decompressobj()
        body = short_enough(packed.decompress(self.read(chunks[0], struct.unpack("<I", self.read(tree + 24, 4))[0]), MAX_BODY + 1))
        if not packed.eof:
            raise ValueError("the HDF5 data is cut short")
        return body


class RemoteFile:
    """Parts of a file on the server; blocks once read are remembered."""

    def __init__(self, url):
        self.url, self.blocks = url, {}

    def __call__(self, offset, size):
        first, last = offset // RADAR_BLOCK, (offset + max(size, 1) - 1) // RADAR_BLOCK
        if last - first > 64:
            raise ValueError("too much is asked of the radar file")
        missing = [b for b in range(first, last + 1) if b not in self.blocks]
        if missing:
            data = self.fetch(missing[0] * RADAR_BLOCK, (missing[-1] + 1) * RADAR_BLOCK)
            for i, b in enumerate(range(missing[0], missing[-1] + 1)):
                self.blocks[b] = data[i * RADAR_BLOCK:(i + 1) * RADAR_BLOCK]
        at = offset - first * RADAR_BLOCK
        return b"".join(self.blocks[b] for b in range(first, last + 1))[at:at + size]

    def fetch(self, start, end):
        HOSTS.ask(urllib.parse.urlsplit(self.url).netloc, self.url)
        HOSTS.turn(urllib.parse.urlsplit(self.url).netloc)
        req = urllib.request.Request(self.url, headers={"User-Agent": f"weather-exporter/{__version__} (+https://github.com/sergesvalov/exporters)",
                                                        "Range": f"bytes={start}-{end - 1}"})
        with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
            if resp.status != 206:
                raise ValueError("the server gives only the whole radar file")
            return resp.read(end - start)


def radar_samples():
    """For every cell 4 x 4 points: (degree of the azimuth, distance in units of 100 m), 16 in a row for a cell."""
    degrees, distances = array("H"), array("H")
    for i in range(RADAR_SIDE * RADAR_SIDE):
        row, col = divmod(i, RADAR_SIDE)
        for k in range(16):
            x = (col + (k % 4 + 0.5) / 4) * RADAR_CELL - RADAR_REACH
            y = RADAR_REACH - (row + (k // 4 + 0.5) / 4) * RADAR_CELL
            degrees.append(int(math.degrees(math.atan2(x, y)) % 360) % 360)
            distances.append(int(math.hypot(x, y) * 10))
    return degrees, distances


def read_radar(read, samples):
    """One picture: a byte for a cell of RADAR_CELL km, row by row from the north-west; dBZ, 0 = no rain."""
    f = Hdf5(read)
    sweep = f.attributes(f.find(RADAR_SWEEP + "/how"), ("range_step", "range_start", "bin_count"))
    moment = f.find(RADAR_SWEEP + "/moment_0")
    about = f.attributes(moment, ("moment", "format", "dyn_range_min", "dyn_range_max"))
    if about.get("moment") != "Zh" or about.get("format") != "UV16" or abs(sweep["range_step"] - 100) > 0.1 or sweep.get("range_start"):
        raise ValueError("another kind of radar picture")
    values, bins = array("H", f.data(moment)), int(sweep["bin_count"])
    if sys.byteorder == "big":
        values.byteswap()
    header, rays = f.data(f.find(RADAR_SWEEP + "/ray_header")), len(values) // bins
    azimuths = [struct.unpack_from("<d", header, i * (len(header) // rays))[0] for i in range(rays)]  # azimuth_start is the first field
    row_of = {int(a + 0.5) % 360: i * bins for i, a in enumerate(azimuths)}  # every sweep starts at its own azimuth
    if len(row_of) < 350 or bins < RADAR_REACH * 10:
        raise ValueError("the radar picture is not complete")
    rows = [row_of.get(d, row_of.get((d + 1) % 360, row_of.get((d - 1) % 360))) for d in range(360)]
    if None in rows:
        raise ValueError("the radar picture has a gap")
    low, step = about["dyn_range_min"], (about["dyn_range_max"] - about["dyn_range_min"]) / 65535
    out, (degrees, distances) = bytearray(RADAR_SIDE * RADAR_SIDE), samples
    for i in range(len(out)):
        found = [v for k in range(i * 16, i * 16 + 16) if (distances[k] < RADAR_REACH * 10) and (v := values[rows[degrees[k]] + distances[k]])]
        if len(found) >= 6:  # single specks are birds, ships and noise; the upper quarter, as the edges of a shower are weak
            out[i] = max(0, min(99, round(low + step * sorted(found)[len(found) * 3 // 4])))
    return bytes(out)


def wet_cells(grid):
    return {divmod(i, RADAR_SIDE) for i, v in enumerate(grid) if v >= RADAR_WET}


def without(cells, grid):
    out = bytearray(grid)
    for row, col in cells:
        out[row * RADAR_SIDE + col] = 0
    return bytes(out)


def rain_motion(before, after, seconds):
    """(km/h to the east, km/h to the north) between two pictures, None when the rain cannot be recognised."""
    old, new = sorted(wet_cells(before)), wet_cells(after)
    if len(old) < RADAR_FEW or len(new) < RADAR_FEW or seconds <= 0:
        return None
    old = old[::len(old) // 600 + 1]
    far = int(RADAR_FASTEST * seconds / 3600 / RADAR_CELL)
    share, _, row, col = max((sum((r + dr, c + dc) in new for r, c in old) / len(old), -dr * dr - dc * dc, dr, dc)
                             for dr in range(-far, far + 1) for dc in range(-far, far + 1) if dr * dr + dc * dc <= far * far)
    speed = RADAR_CELL * 3600 / seconds
    return (round(col * speed, 1), round(-row * speed, 1)) if share >= RADAR_ALIKE else None


def radar_place(radar, point):
    """(row, column) in the picture, may be fractional."""
    x = (point["longitude"] - radar["longitude"]) * 111.32 * math.cos(math.radians((radar["latitude"] + point["latitude"]) / 2))
    y = (point["latitude"] - radar["latitude"]) * 110.95
    return (RADAR_REACH - y) / RADAR_CELL, (x + RADAR_REACH) / RADAR_CELL


def radar_wind_url():
    return FORECAST_URL + "?" + urllib.parse.urlencode({"latitude": 35.0, "longitude": 33.0, "timezone": "GMT", "timeformat": "unixtime", "forecast_days": 2, "wind_speed_unit": "kmh",
                                                        "hourly": f"wind_speed_{RADAR_WIND_LEVEL}hPa,wind_direction_{RADAR_WIND_LEVEL}hPa"})


def read_radar_wind(text):
    """[(time, km/h to the east, km/h to the north)] by the hour."""
    h = json.loads(text)["hourly"]
    return [(t, -v * math.sin(math.radians(d)), -v * math.cos(math.radians(d)))
            for t, v, d in zip(h["time"], h[f"wind_speed_{RADAR_WIND_LEVEL}hPa"], h[f"wind_direction_{RADAR_WIND_LEVEL}hPa"]) if v is not None and d is not None]


def steering(seen, wind):
    """The motion to reckon with: of the pictures while it agrees with the wind aloft, otherwise the wind; None = neither is known."""
    if not seen or not wind:
        return seen or wind
    turn = abs((math.degrees(math.atan2(*seen) - math.atan2(*wind)) + 180) % 360 - 180)
    fast, slow = max(math.hypot(*seen), math.hypot(*wind)), min(math.hypot(*seen), math.hypot(*wind))
    return seen if fast < 15 or turn <= RADAR_TURN and fast <= 2 * slow + 15 else wind


def wet_ahead(wet, motion, where, minutes):
    """Whether it will rain over the point in `minutes`: what will be here then is now that far upwind; the further, the less exactly."""
    east, north = (v * minutes / 60 for v in motion or (0, 0))
    row, col, reach = where[0] + north / RADAR_CELL, where[1] - east / RADAR_CELL, (RADAR_AIM[0] + RADAR_AIM[1] * math.hypot(east, north)) / RADAR_CELL
    around_it = range(int(-reach) - 1, int(reach) + 2)
    return sum((int(row) + r, int(col) + c) in wet for r in around_it for c in around_it if math.hypot(int(row) + r + 0.5 - row, int(col) + c + 0.5 - col) <= reach) >= 2


def rain_end(grid, motion, where):
    """Minutes until the rain over the point is gone for RADAR_END_QUIET at least; None = it does not rain, or no end within RADAR_PROMISE is seen."""
    middle = RADAR_SIDE / 2
    if not motion or math.hypot(where[0] - middle, where[1] - middle) * RADAR_CELL > RADAR_END_REACH:
        return None
    wet = wet_cells(grid)
    if not wet_ahead(wet, motion, where, 0):
        return None
    dry = 0
    for minutes in range(3, RADAR_PROMISE + RADAR_END_QUIET + 1, 3):
        dry = 0 if wet_ahead(wet, motion, where, minutes) else dry + 3
        if dry > RADAR_END_QUIET:
            return minutes - RADAR_END_QUIET
    return None


def rain_arrival(grid, motion, where):
    """(strongest echo over the point now, minutes until the rain is there: 0 = already, None = not expected, km to the nearest rain or None)."""
    def around(row, col):
        cells = [(int(row) + r, int(col) + c) for r in (-1, 0, 1) for c in (-1, 0, 1)]
        return [grid[r * RADAR_SIDE + c] for r, c in cells if 0 <= r < RADAR_SIDE and 0 <= c < RADAR_SIDE]

    now = max(around(*where), default=0)
    # three wet cells together, not a speck
    near = sorted(math.hypot(r + 0.5 - where[0], c + 0.5 - where[1]) * RADAR_CELL for r, c in wet_cells(grid))[2:3]
    near = round(near[0]) if near else None
    wet = wet_cells(grid)
    for minutes in range(0, RADAR_AHEAD + 1 if motion else 1, 3):
        if wet_ahead(wet, motion, where, minutes):
            return now, minutes, near
    return now, None, near


def mqtt_text(value):
    return struct.pack(">H", len(value)) + value.encode()


def mqtt_packet(kind, body):
    size, length = b"", len(body)
    while True:
        length, low = divmod(length, 128)
        size += bytes([low | (128 if length else 0)])
        if not length:
            return bytes([kind]) + size + body


def read_mqtt(stream):
    """(type byte, body) of the next packet."""
    def exactly(n):
        data = stream.read(n)
        if len(data) < n:
            raise ConnectionError("the broker hung up")
        return data

    kind, size = exactly(1)[0], 0
    for i in range(4):
        low = exactly(1)[0]
        size |= (low & 127) << 7 * i
        if low < 128:
            break
    if size > 1 << 20:
        raise ValueError("the broker sent too much")
    return kind, exactly(size)


def radar_news(host, clock=time.time, silence=2700):
    """Names of new radar files, as the broker tells them, and None every now and then. Ends with an exception when the connection breaks or is silent for long."""
    with socket.create_connection((host, 8883), timeout=30) as raw, ssl.create_default_context().wrap_socket(raw, server_hostname=host) as sock:
        stream = sock.makefile("rb")
        # everyone/everyone is the public account of the WMO brokers
        sock.sendall(mqtt_packet(0x10, mqtt_text("MQTT") + b"\x04\xc2\0\x3c" + mqtt_text("weather-" + os.urandom(6).hex()) + mqtt_text("everyone") * 2))
        kind, body = read_mqtt(stream)
        if kind != 0x20 or body[1]:
            raise ConnectionError("the broker refused")
        sock.sendall(mqtt_packet(0x82, b"\0\1" + b"".join(mqtt_text(t) + b"\0" for t in RADAR_TOPICS)))
        heard, asked = clock(), clock()
        while clock() - heard < silence:
            if select.select([sock], [], [], 0 if sock.pending() else 20)[0] or sock.pending():
                kind, body = read_mqtt(stream)
                if kind >> 4 == 3:
                    found = RADAR_FILE.search(body.decode("utf-8", "replace"))
                    if found:
                        heard = clock()
                        yield found.group(0)
            else:
                yield None
            if clock() - asked > 25:
                sock.sendall(b"\xc0\0")
                asked = clock()
        raise TimeoutError("no radar pictures for long")


class Radar:
    """Follows the rain over Cyprus. Nothing is told to anybody yet: the expectations are kept in DATA_DIR and compared with the airports."""

    def __init__(self, points, clock=time.time, open_file=RemoteFile, ask_wind=lambda: http_get(radar_wind_url())):
        self.clock, self.open_file, self.lock, self.samples = clock, open_file, threading.Lock(), None
        self.last, self.frames, self.state, self.errors = {}, {r: [] for r in RADARS}, {}, {r: 0 for r in RADARS}
        self.ask_wind, self.wind, self.wind_at = ask_wind, [], -math.inf
        self.taught()
        self.waiting = {}  # name of a file -> [when to ask, attempts made]
        self.points, self.spare, self.others = {r: {} for r in RADARS}, {r: {} for r in RADARS}, {}
        for p in points:
            covering = [r for r in sorted(RADARS, key=lambda r: kilometres(RADARS[r], p)) if kilometres(RADARS[r], p) <= RADAR_REACH - RADAR_EDGE]
            for radar, points in zip(covering, (self.points, self.spare)):  # the nearest one, and the other for when it is silent
                points[radar][str(p["id"])] = radar_place(RADARS[radar], p)

    def wanted(self, radar, at):
        now, last = self.clock(), self.last.get(radar, 0)
        if at <= last or now - at > RADAR_LATE or at - now > 600:
            return False
        rain = self.frames[radar] and len(wet_cells(self.frames[radar][-1][1])) >= RADAR_FEW
        return bool(rain) or at - last >= RADAR_QUIET_SECONDS

    def take(self, name):
        """Reads the file when it is worth it. True = it was read."""
        found = RADAR_FILE.fullmatch(name)
        radar, at = found.group(1), datetime.strptime(found.group(2), "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc).timestamp()
        if not self.wanted(radar, at):
            return False
        self.samples = self.samples or radar_samples()
        self.add(radar, at, read_radar(self.open_file(RADAR_URL.format(name)), self.samples))
        self.last[radar] = at
        return True

    def step(self, name=None):
        """Remembers a new name and reads the files whose time has come."""
        now = self.clock()
        if name:
            self.waiting.setdefault(name, [now, 0])  # several brokers tell the same
        for file, task in sorted(self.waiting.items(), key=lambda x: x[0][-20:]):
            if task[0] > now:
                continue
            try:
                self.take(file)
            except Exception as e:  # not there yet, or not whole
                if task[1] < len(RADAR_RETRIES):
                    task[0], task[1] = now + RADAR_RETRIES[task[1]], task[1] + 1
                    continue
                self.errors[RADAR_FILE.fullmatch(file).group(1)] += 1
                log(f"radar {file}: {type(e).__name__}: {e}")
            task[0] = math.inf  # done; remembered, as it is announced again and again
        self.waiting = dict(list(self.waiting.items())[-50:])

    def add(self, radar, at, raw):
        self.taught()
        grid = without(self.echoes[radar], raw)
        kept = [f for f in self.frames[radar] if at - f[0] <= 2400]
        older = [f for f in kept if at - f[0] >= 480]
        # the picture before: in twenty minutes a shower changes beyond recognition
        seen = next((m for f in reversed(older) if (m := rain_motion(f[1], grid, at - f[0]))), None)
        wind = self.wind_aloft(at)
        motion = steering(seen, wind)
        points = {p: (*rain_arrival(grid, motion, where), rain_end(grid, motion, where)) for p, where in self.points[radar].items()}
        spare = {p: (*rain_arrival(grid, motion, where), rain_end(grid, motion, where)) for p, where in self.spare[radar].items()}
        with self.lock:
            self.others.update({p: {"time": int(at), "dbz": d, "minutes": m, "nearest_km": k, "ends_in": e} for p, (d, m, k, e) in spare.items()})
            self.frames[radar] = [*kept, (at, grid)]
            self.state[radar] = {"time": int(at), "wet_cells": len(wet_cells(grid)), "motion": motion, "seen": seen, "wind": wind,
                                 "points": {p: {"dbz": d, "minutes": m, "nearest_km": k, "ends_in": e} for p, (d, m, k, e) in points.items()}}
        day = os.path.join(DATA_DIR, "radar", radar, time.strftime("%Y-%m-%d", time.gmtime(at)))
        os.makedirs(os.path.dirname(day), exist_ok=True)
        # the pictures are kept too, as they came: another way of reckoning can be tried on them
        for ending, row in ((".points.jsonl.gz", [int(at), motion, points, seen, wind, len(self.echoes[radar])]), (".grids.jsonl.gz", [int(at), base64.b64encode(zlib.compress(raw, 9)).decode()])):
            with gzip.open(day + ending, "at", encoding="utf-8") as f:
                f.write(json.dumps(row, separators=(",", ":")) + "\n")
        self.forget(radar)

    def wind_aloft(self, at):
        """(km/h to the east, km/h to the north) of the hour, None when it is not known."""
        now = self.clock()
        if now - self.wind_at > RADAR_WIND_SECONDS:
            self.wind_at = now
            try:
                self.wind = read_radar_wind(self.ask_wind())
            except (OSError, ValueError, KeyError) as e:
                log(f"radar wind: {type(e).__name__}: {e}")
                self.wind_at = now - RADAR_WIND_SECONDS + RETRY_SECONDS
        near = min(self.wind, key=lambda w: abs(w[0] - at), default=None)
        return (round(near[1], 1), round(near[2], 1)) if near and abs(near[0] - at) <= 5400 else None

    def forget(self, radar):
        folder, first = os.path.join(DATA_DIR, "radar", radar), time.strftime("%Y-%m-%d", time.gmtime(self.clock() - RADAR_KEEP_DAYS * DAY))
        for name in os.listdir(folder):
            if re.match(r"\d{4}-\d\d-\d\d\.", name) and name[:10] < first:
                os.remove(os.path.join(folder, name))

    def taught(self):
        """What the engine has learnt from the kept expectations and pictures."""
        found = TAUGHT.get("radar") or {}
        self.rule, self.ends = tuple(found.get("rule") or RADAR_RULES[0]), found.get("ends") or {"said": 0, "right": 0}
        self.echoes = {r: {tuple(c) for c in (found.get("echoes") or {}).get(r, ())} for r in RADARS}
        return found

    def place(self, place_id):
        """What the radar sees around a place, None = nothing is known about it."""
        self.taught()
        with self.lock:
            found = [{"time": s["time"], **s["points"][place_id]} for s in self.state.values() if place_id in s["points"]]
            found += [self.others[place_id]] if place_id in self.others else []
        p = next((p for p in found if self.clock() - p["time"] <= RADAR_SILENT), found[0] if found else None)
        proven = self.ends["said"] < RADAR_END_CASES or self.ends["right"] >= RADAR_END_RIGHT * self.ends["said"]
        return p and {**p, "minutes": radar_expected(self.rule, p["minutes"], p["nearest_km"]), "ends_in": p["ends_in"] if proven else None}

    def document(self):
        check = self.taught().get("check") or {}
        with self.lock:
            state = dict(self.state)
        return {"radars": state, "check": check, "ends": self.ends, "promise_minutes": RADAR_PROMISE, "rule": {"minutes_sooner": self.rule[0], "close_km": self.rule[1]}, "echoes": {r: sorted(cells) for r, cells in self.echoes.items()}}

    def metrics(self):
        m = Metrics()
        with self.lock:
            for r in RADARS:
                if r in self.state:
                    m.add("weather_radar_last_picture_timestamp_seconds", self.state[r]["time"], {"radar": r}, "Time of the last radar picture that was read.")
                m.add("weather_radar_errors_total", self.errors[r], {"radar": r}, "Radar pictures that could not be read since start.", "counter")
        return m.render()

    def run(self):
        turn = 0
        while True:
            host = RADAR_BROKERS[turn % len(RADAR_BROKERS)]
            try:
                for name in radar_news(host, self.clock):
                    self.step(name)
            except Exception as e:  # the radar must not stop the exporter
                log(f"radar news of {host}: {type(e).__name__}: {e}")
            turn += 1
            time.sleep(60)


def radar_expected(rule, minutes, nearest_km):
    """Minutes until the rain by the rule (sooner, close). Rain that comes from farther than `close` km is later than any warning: on its way half of it goes out or passes by."""
    early, close = rule
    if not minutes:
        return minutes
    minutes = max(5, minutes - early)
    return minutes if nearest_km is None or nearest_km <= close else max(minutes, RADAR_PROMISE + 1)
