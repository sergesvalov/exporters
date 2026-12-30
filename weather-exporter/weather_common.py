"""Shared by the parts of the weather exporter: settings, addresses of the sources, the pace of the requests, what is kept on the disk."""
import contextlib
import io
import gzip
import json
import math
import os
import pathlib
import random
import sqlite3
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

__version__ = "1.33.0"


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


OFF = ("0", "false", "no", "off", "none", "-", "")


def as_bool(value):
    return str(value).strip().lower() not in OFF


def optional(value):
    """A source setting: its value, or '' when it is turned off ('off', 'none', ...)."""
    return "" if str(value).strip().lower() in OFF else str(value).strip()


PORT = int(setting("PORT", "port", 9878))
LISTEN_ADDRESS = setting("LISTEN_ADDRESS", "listen_address", "0.0.0.0")
LOCATION_NAME = str(setting("LOCATION_NAME", "location_name", "Paphos"))
LATITUDE = float(setting("LATITUDE", "latitude", 34.7754))
LONGITUDE = float(setting("LONGITUDE", "longitude", 32.4245))
TIMEZONE = str(setting("TIMEZONE", "timezone", "Asia/Nicosia"))
FORECAST_DAYS = min(16, max(1, int(setting("FORECAST_DAYS", "forecast_days", 7))))
FORECAST_HOURS = min(168, max(1, int(setting("FORECAST_HOURS", "forecast_hours", 48))))
METAR_STATION = optional(setting("METAR_STATION", "metar_station", "LCPH")).upper()
WMO_CITY_ID = optional(setting("WMO_CITY_ID", "wmo_city_id", "1442"))
AIR_STATION = optional(setting("AIR_STATION", "air_station", ""))
SEA = as_bool(setting("SEA", "sea", "false"))
METEOALARM_COUNTRY = optional(setting("METEOALARM_COUNTRY", "meteoalarm_country", "cyprus")).lower()
METEOALARM_AREAS = [a.lower() for a in as_list(setting("METEOALARM_AREAS", "meteoalarm_areas", []))]
AIR_QUALITY = as_bool(setting("AIR_QUALITY", "air_quality", "true"))
REQUEST_TIMEOUT = float(setting("REQUEST_TIMEOUT", "request_timeout", 20))
MAX_BODY = 20 << 20  # bytes of one answer, unpacked: the whole exporter usually takes less than 100 MB
INTERVALS = {  # seconds between polls of each source (minimum 60)
    "forecast": int(setting("FORECAST_SECONDS", "forecast_seconds", 900)),
    "air_quality": int(setting("AIR_QUALITY_SECONDS", "air_quality_seconds", 3600)),
    "metar": int(setting("METAR_SECONDS", "metar_seconds", 1200)),
    "official": int(setting("OFFICIAL_SECONDS", "official_seconds", 3600)),
    "warnings": int(setting("WARNINGS_SECONDS", "warnings_seconds", 900)),
    "kktc_station": 1800,  # hourly observations
    "air_station": 1800,  # hourly measurements
    "air_global": 10800,  # the second opinion, a coarse grid
    "air_silam": 21600,  # computed once a day, a slow server
    "models": 21600,  # how far the weather models disagree
    "ensemble": 43200,  # chances of rain by the ensembles, collected for a comparison
    "lessons": 86400,  # how wrong they were
    "roshydromet": 1800,
    "ims": 900,
    "kktc_official": 3600,
    "kktc_warnings": 1800,
    "marine": 3600,
    "stations_metar": 1200,  # reported once or twice an hour
    "stations_synop": 3600,  # reported every three hours
}
DATA_DIR = optional(setting("DATA_DIR", "data_dir", ""))  # where the archive is kept; empty = nothing is written
ARCHIVE_PLACES = as_list(setting("ARCHIVE_PLACES", "archive_places", []))  # ids of the places whose past years are fetched into DATA_DIR
ARCHIVE_YEARS = int(setting("ARCHIVE_YEARS", "archive_years", 2))
RADAR = as_bool(setting("RADAR", "radar", "false"))  # follow the rain over Cyprus by its two radars; needs DATA_DIR
GAUGES = as_bool(setting("GAUGES", "gauges", "false"))  # collect the automatic stations of the Department of Meteorology of Cyprus
API_CACHE_SECONDS = 30  # /api/weather is rebuilt at most this often, however many clients ask
HISTORY_CACHE_SECONDS = 600  # /api/history asks the source at most this often per place
HISTORY_DAYS = 7  # full days before today in /api/history
PLACES = setting("PLACES", "places", [])  # other places of /api/weather, see README.md
PLACES = json.loads(PLACES) if isinstance(PLACES, str) else PLACES
STATIONS = setting("STATIONS", "stations", [])  # instruments around the places: the reader picks the nearest, see README.md
STATIONS = json.loads(STATIONS) if isinstance(STATIONS, str) else STATIONS
STATION_RADIUS = 80  # km from a place
RETRY_SECONDS = 300  # after a failure, try again this soon; twice as long after each next one, up to the normal interval
IDLE_SECONDS = int(setting("IDLE_SECONDS", "idle_seconds", 0))  # poll interval of a place without users; 0: every place counts as used
ACTIVE_SECONDS = 3 * 3600  # a place stays in use this long after a request with `for`
CHECK_SECONDS = 6 * 3600  # the models are asked this often when it is not a person who asks
MODELS = ("forecast", "air_quality", "air_global", "air_silam", "marine", "models", "ensemble")  # computed a few times a day
PLACE_FORECAST_SECONDS = 1800  # the forecast of the places without metrics
MINUTE, HOUR, DAY = 60, 3600, 86400
LIMITS = {  # what a service allows an address, (seconds, amount); a request for more than 10 variables is several for Open-Meteo
    "open-meteo.com": ((MINUTE, 600), (HOUR, 5000), (DAY, 10000)),
    "aviationweather.gov": ((MINUTE, 100), (DAY, 5000)),  # no daily limit is stated
    "api.mymemory.translated.net": ((DAY, 5000),),  # characters
    "agromet.dom.org.cy": ((MINUTE, 60), (DAY, 4000)),  # parts of the radar files; no limit is stated
    "thredds.silam.fmi.fi": ((5 * MINUTE, 600), (DAY, 1000)),
}
OWN_LIMIT = ((MINUTE, 60), (DAY, 1000))  # our own ceiling where the service states none
QUOTA_STOP = 0.75  # nobody is served past this share of a limit
QUOTA_IDLE = 0.4  # and the places without users past this one
QUOTA_ARCHIVE = 0.3  # the archive of past years is filled only below this one
GAPS = {"open-meteo.com": 0.3, "agromet.dom.org.cy": 0.3, "api.mymemory.translated.net": 0.5}  # seconds between two requests to one service: parts of one answer
GAP = 2.0  # and to any other
SPREAD = 0.1  # a poll comes later by a random part of its interval up to this share, SPREAD_MOST seconds at most: not everything at once, not at the same second
SPREAD_MOST = 45
REFUSED_SECONDS = 3600  # after "401" or "403" the host is left alone this long: asking again only makes it worse
PAUSE_SECONDS = 120  # after "429 too many requests" the whole host is left alone this long, or as long as it says

FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
ENSEMBLE_URL = "https://ensemble-api.open-meteo.com/v1/ensemble"
ENSEMBLE_COST = 9.1  # every member is a variable: the service says so itself in X-RateLimit-Cost
MARINE_URL = "https://marine-api.open-meteo.com/v1/marine"
AIR_QUALITY_URL = "https://air-quality-api.open-meteo.com/v1/air-quality"
PAST_FORECASTS_URL = "https://previous-runs-api.open-meteo.com/v1/forecast"  # what was forecast a day before
PAST_METAR_URL = "https://mesonet.agron.iastate.edu/cgi-bin/request/asos.py"  # Iowa State University, reports of all airports, keyless
METAR_URL = "https://aviationweather.gov/api/data/metar"
SYNOP_URL = "https://www.ogimet.com/cgi-bin/getsynop"  # keyless; asks not to be polled often
WMO_URL = "https://worldweather.wmo.int/en/json/{}_en.json"
CYPRUS_AIR_URL = "https://www.airquality.dli.mlsi.gov.cy/"  # Department of Labour Inspection, reference stations
ARMENIA_AIR_URL = "https://airquality.am/en/air-quality-app/v1/region/{}.json"  # sensors of the city and of volunteers, hourly means
GEORGIA_AIR_URL = "https://air.gov.ge/api/get_data_1hour/"  # National Environmental Agency, reference stations
SILAM_URL = "https://thredds.silam.fmi.fi/thredds/ncss/grid/silam_europe_v6_1_1/silam_europe_v6_1_1_best.ncd"
SILAM_GLOBAL_URL = "https://thredds.silam.fmi.fi/thredds/ncss/grid/silam_glob_v6_1_sfc/silam_glob_v6_1_sfc_best.ncd"
ROSHYDROMET_URL = "https://meteoinfo.ru/hmc-output/cap/cap-feed/ru/atom.xml"  # in the WMO register of alerting authorities
IMS_URL = "https://ims.gov.il/sites/default/files/ims_data/xml_files/"  # Israel Meteorological Service, open XML files
TRANSLATE_URL = "https://api.mymemory.translated.net/get"  # keyless, 5000 characters a day
GAUGES_URL = "https://www.dom.org.cy/AWS/OpenData/CyDoM.xml"  # Department of Meteorology of Cyprus, open file of its automatic stations
KKTC_URL = "http://kktcmeteor.org/"  # no HTTPS there
METEOALARM_URL = "https://feeds.meteoalarm.org/feeds/meteoalarm-legacy-atom-{}"
FEED_ACCEPT = "application/atom+xml, application/xml;q=0.9, */*;q=0.8"

KNOT = 0.514444  # m/s
FOOT = 0.3048  # m
STATUTE_MILE = 1609.344  # m
OKTAS = {"SKC": 0, "CLR": 0, "NSC": 0, "NCD": 0, "CAVOK": 0, "FEW": 2, "SCT": 4, "BKN": 7, "OVC": 8, "OVX": 8}
LEVELS = {"yellow": 1, "orange": 2, "red": 3}
SEVERITY_LEVELS = {"minor": 1, "moderate": 1, "severe": 2, "extreme": 3}


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


def number(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def scaled(value, factor):
    v = number(value)
    return None if v is None else round(v * factor, 6)


def esc(v):
    return str(v).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


class Metrics:
    def __init__(self, const=None):
        self.lines, self.meta, self.seen = [], {}, set()
        self.const = const or {}

    def add(self, name, value, labels=None, help_="", type_="gauge"):
        value = number(value)
        if value is None:
            return
        self.meta.setdefault(name, (help_, type_))
        lab = ",".join(f'{k}="{esc(v)}"' for k, v in {**self.const, **(labels or {})}.items())
        if (name, lab) in self.seen:
            return  # a duplicate series would make Prometheus reject the whole scrape
        self.seen.add((name, lab))
        text = str(int(value)) if value.is_integer() else repr(value)
        self.lines.append((name, f"{name}{{{lab}}} {text}" if lab else f"{name} {text}"))

    def render(self, skip_meta=()):
        out, seen = [], set(skip_meta)
        for name, line in sorted(self.lines, key=lambda x: x[0]):
            if name not in seen:
                seen.add(name)
                h, t = self.meta[name]
                out += [f"# HELP {name} {h}", f"# TYPE {name} {t}"]
            out.append(line)
        return "\n".join(out) + "\n" if out else ""


def local_ts(text, utc_offset_seconds):
    """'2026-12-06T06:43' in a fixed UTC offset -> Unix time, or None."""
    try:
        dt = datetime.fromisoformat(str(text))
    except ValueError:
        return None
    return dt.replace(tzinfo=timezone(timedelta(seconds=int(utc_offset_seconds or 0)))).timestamp()


H = {  # help texts shared by model and station series
    "temperature": "Air temperature at 2 m, degrees Celsius.",
    "dew_point": "Dew point at 2 m, degrees Celsius.",
    "humidity": "Relative humidity at 2 m (0-1).",
    "pressure": "Air pressure reduced to mean sea level, hPa.",
    "wind": "Wind speed at 10 m, metres per second.",
    "gust": "Wind gusts at 10 m, metres per second.",
    "direction": "Direction the wind comes from, degrees (0 = north).",
    "clouds": "Cloud cover (0-1); a station reports the densest layer in oktas / 8.",
}


class Values:
    """Collects what a builder adds as plain values instead of Prometheus lines."""

    def __init__(self):
        self.items = []

    def add(self, name, value, labels=None, help_="", type_="gauge"):
        value = number(value)
        if value is not None:
            self.items.append((name, value, labels or {}))

    def pick(self, names):
        """{metric: key} -> {key: value}, None for what the source did not report."""
        found = {name: value for name, value, _ in self.items}
        return {key: found.get(name) for name, key in names.items()}


AIR_DAILY = {"european_aqi": "aqi", "pm10": "pm10", "pm2_5": "pm2_5", "dust": "dust"}


DUST_HIGH = 150  # micrograms per cubic metre of the model's dust; the clients call it "much dust"
PM10_HIGH = 120  # of a station, where the European index turns "poor"
WAVE_GAP = 2 * 3600  # a shorter lull does not end a wave


def waves(points, high):
    """[(hour, value)] -> spells of high values. start is None when the series begins inside a spell, end is
    None while it lasts at the end of the series."""
    points = sorted((t, v) for t, v in points if t is not None and v is not None)
    out = []
    for t, v in points:
        if v < high:
            continue
        if out and t - out[-1]["last"] <= WAVE_GAP:
            out[-1].update(last=t, peak=max(out[-1]["peak"], round(v)))
        else:
            out.append({"start": None if t == points[0][0] else t, "last": t, "peak": round(v)})
    return [{"start": w["start"], "end": w["last"] + 3600 if points[-1][0] - w["last"] >= WAVE_GAP else None, "peak": w["peak"]} for w in out]


def column(block, field, i):
    values = block.get(field) or []
    return number(values[i]) if i < len(values) else None


def kilometres(a, b):
    east = (a["longitude"] - b["longitude"]) * math.cos(math.radians(a["latitude"]))
    return math.hypot(a["latitude"] - b["latitude"], east) * 111.2


def place_info(p):
    """A configured place with its defaults; without metar / wmo_city these sources are off."""
    return {"id": str(p["id"]), "name": str(p.get("name") or p["id"]), "region": str(p.get("region") or ""),
            "latitude": float(p["latitude"]), "longitude": float(p["longitude"]),
            "metar": optional(p.get("metar") or "").upper(), "wmo_city": optional(p.get("wmo_city") or ""),
            "kktc_station": str(p.get("kktc_station") or ""), "kktc_forecast": str(p.get("kktc_forecast") or ""),
            "air_station": optional(p.get("air_station") or ""), "sea": as_bool(p.get("sea") or "false"),
            "timezone": str(p.get("timezone") or TIMEZONE), "roshydromet_area": str(p.get("roshydromet_area") or ""),
            "georgia_station": str(p.get("georgia_station") or ""), "armenia_city": str(p.get("armenia_city") or ""), "learn": str(p.get("learn") or ""), "gauge": str(p.get("gauge") or ""), "sea_point": [float(v) for v in p.get("sea_point") or []], "ims_city": str(p.get("ims_city") or ""),
            "ims_areas": [str(a).lower() for a in p.get("ims_areas") or []], "warnings": as_bool(p.get("warnings", "true"))}


HOME = {"id": "", "name": LOCATION_NAME, "region": "", "latitude": LATITUDE, "longitude": LONGITUDE,
        "metar": METAR_STATION, "wmo_city": WMO_CITY_ID, "kktc_station": "", "kktc_forecast": "",
        "air_station": AIR_STATION, "sea": SEA, "timezone": TIMEZONE, "roshydromet_area": "",
        "georgia_station": "", "armenia_city": "", "gauge": "", "ims_city": "", "ims_areas": [], "warnings": True}


def no_metrics(_m, _data):
    pass


# --- Requests: the pace, the limits, what a source has already said ------------------------------
def cost(host, url):
    """What the service counts for a request: Open-Meteo 1.5 calls for 15 variables (each of `models` has its own), MyMemory characters, the others one."""
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
    if host == "api.mymemory.translated.net":
        return len("".join(query.get("q", [])))
    if host == "open-meteo.com":
        if url.startswith(ENSEMBLE_URL):
            return ENSEMBLE_COST
        models = len(query.get("models", [""])[0].split(","))
        if "start_date" in query:
            first, last = (datetime.strptime(query[k][0], "%Y-%m-%d") for k in ("start_date", "end_date"))
            return max(1.0, ((last - first).days + 1) / 14) * max(1.0, len(query["hourly"][0].split(",")) / 10)
        weeks = max(1.0, int(query.get("past_days", ["0"])[0]) / 14)  # a longer period is several requests too
        return max(1.0, weeks * models * sum(len(v.split(",")) for k in ("current", "minutely_15", "hourly", "daily") for v in query.get(k, [])) / 10)
    return 1


def spread(seconds):
    return random.uniform(0, min(SPREAD_MOST, seconds * SPREAD))


class Hosts:
    """Requests sent to every service: how much of its limits is used, and who asked to wait (429). Kept in memory."""

    def __init__(self, clock=time.time):
        self.clock, self.lock, self.sent, self.until = clock, threading.Lock(), {}, {}
        self.turns = {}  # host -> when the next request may go
        self.windows = {}  # (host, seconds) -> [number of the window, used in it, used in the one before]
        self.reader = threading.local()  # .idle: this thread asks for a place without users

    @staticmethod
    def name(host):
        return "open-meteo.com" if host.endswith(".open-meteo.com") else host  # its services share the limit

    def used(self, host, more=0):
        """The largest used share of the limits of the service, over a sliding window."""
        worst = 0.0
        for seconds, amount in LIMITS.get(host, OWN_LIMIT):
            number_now, part = divmod(self.clock(), seconds)
            w = self.windows.get((host, seconds), [number_now, 0, 0])
            if w[0] != number_now:
                w = [number_now, 0, w[1] if w[0] == number_now - 1 else 0]
            worst = max(worst, (w[1] + more + w[2] * (1 - part / seconds)) / amount)
            self.windows[host, seconds] = w
        return worst

    def ask(self, address, url=""):
        host = self.name(address)
        with self.lock:
            if self.clock() < self.until.get(host, 0):
                raise OSError(f"{host} asked to wait, not asked")
            idle, price = getattr(self.reader, "idle", False), cost(host, url)
            if self.used(host, price) > (QUOTA_IDLE if idle else QUOTA_STOP):
                raise OSError(f"the limit of {host} is kept for {'the places in use' if idle else 'safety'}, not asked")
            for seconds, _ in LIMITS.get(host, OWN_LIMIT):
                self.windows[host, seconds][1] += price
            self.sent[host] = self.sent.get(host, 0) + 1

    def turn(self, address, sleep=time.sleep):
        """Requests to one service go one after another with a short pause, whichever threads they come from."""
        host = self.name(address)
        with self.lock:
            now = self.clock()
            at = max(now, self.turns.get(host, 0))
            self.turns[host] = at + GAPS.get(host, GAP) * random.uniform(1, 1.5)
        if at > now:
            sleep(at - now)

    def wait(self, host, retry_after):
        seconds = int(retry_after) if str(retry_after or "").isdigit() else PAUSE_SECONDS
        with self.lock:
            self.until[self.name(host)] = self.clock() + min(max(seconds, PAUSE_SECONDS), 86400)

    def metrics(self):
        m = Metrics()
        with self.lock:
            for host, n in sorted(self.sent.items()):
                m.add("weather_requests_total", n, {"host": host}, "Requests sent to the source since start.", "counter")
                m.add("weather_quota_used_ratio", round(self.used(host), 3), {"host": host}, f"Used share of the limit of the service; requests stop at {QUOTA_STOP}.")
        return m.render()


HOSTS = Hosts()


def http_get(url, accept="application/json", timeout=None, encoding="utf-8"):
    host = urllib.parse.urlsplit(url).netloc
    HOSTS.ask(host, url)
    HOSTS.turn(host)
    try:
        return http_read(url, accept, timeout, encoding)
    except urllib.error.HTTPError as e:
        later = e.headers.get("Retry-After") if e.headers else None
        if e.code == 429 or e.code == 503 and later:
            HOSTS.wait(host, later)
        elif e.code in (401, 403):
            HOSTS.wait(host, str(REFUSED_SECONDS))
        raise


FILES = {}  # address of a file -> (headers that ask "has it changed?", its text): an unchanged one is not sent again


def http_read(url, accept, timeout, encoding):
    known, text = FILES.get(url, ({}, None))
    req = urllib.request.Request(url, headers={"User-Agent": f"weather-exporter/{__version__} (+https://github.com/sergesvalov/exporters)",
                                               "Accept": accept, "Accept-Encoding": "gzip", **known})
    try:
        with urllib.request.urlopen(req, timeout=timeout or REQUEST_TIMEOUT) as resp:
            body = short_enough(resp.read(MAX_BODY + 1))
            if resp.headers.get("Content-Encoding") == "gzip":
                body = short_enough(gzip.GzipFile(fileobj=io.BytesIO(body)).read(MAX_BODY + 1))
            text = body.decode(encoding)
            marks = {k: resp.headers.get(v) for k, v in (("If-None-Match", "ETag"), ("If-Modified-Since", "Last-Modified")) if resp.headers.get(v)}
    except urllib.error.HTTPError as e:
        if e.code != 304 or text is None:
            raise
        return text
    if marks and "?" not in url:  # an address with a question is computed anew every time
        FILES[url] = marks, text
    return text


def short_enough(body):
    """A broken source must not fill the memory of the server, also with a small answer that unpacks into a huge one."""
    if len(body) > MAX_BODY:
        raise ValueError(f"the answer is larger than {MAX_BODY >> 20} MB")
    return body


def read_kept(name):
    """A document of the archive, None when it is not there."""
    try:
        with gzip.open(os.path.join(DATA_DIR, name), "rt", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, EOFError, ValueError):
        return None


def keep(name, doc):
    path = os.path.join(DATA_DIR, name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with gzip.open(path + ".new", "wt", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(path + ".new", path)
NOTHING_LEARNT = {"station": "", "days": 0, "error": None, "open_meteo": None, "models": None, "hours": None, "fresh": None, "rain": {}, "snow": {}, "chances": {}, "seen": None}
ENGINE_DB = "engine/engine.db"


class Taught:
    """What weather_engine.py has learnt, read from its database. Without it the forecast is that of Open-Meteo."""

    def __init__(self):
        self.lock, self.stamp, self.docs = threading.Lock(), None, {}

    def get(self, name):
        path = os.path.join(DATA_DIR, ENGINE_DB)
        with self.lock:
            try:
                stamp = (path, os.stat(path).st_mtime_ns) if DATA_DIR else None
            except OSError:
                stamp = None
            if stamp != self.stamp:
                self.stamp, self.docs = stamp, {}
            if stamp and name not in self.docs:
                try:
                    with contextlib.closing(sqlite3.connect(f"{pathlib.Path(path).resolve().as_uri()}?mode=ro", uri=True, timeout=10)) as db:
                        found = db.execute("SELECT doc FROM taught WHERE name = ?", (name,)).fetchone()
                    self.docs[name] = json.loads(found[0]) if found else None
                except (sqlite3.Error, ValueError) as e:  # it is asked again the next time
                    log(f"engine: {type(e).__name__}: {e}")
                    return None
            return self.docs.get(name)

    def lessons(self, place_id):
        return {**NOTHING_LEARNT, **(self.get(f"place:{place_id}") or {})}


TAUGHT = Taught()


def average(values):
    return sum(values) / len(values)


def local_date_of(when, offset):
    return time.strftime("%Y-%m-%d", time.gmtime(when + offset))


def country_of(place_id):
    """The prefix of two letters: ru-moscow -> ru; without one it is Cyprus."""
    head, dash, _ = place_id.partition("-")
    return head if dash and len(head) == 2 else ""


AMOUNT_TRACE = 0.03  # mm: below it one amount is as good as another
AMOUNT_MODELS = 4  # the rain of a day is the mean of so many models at least


def logistic(x):
    return 1 / (1 + math.exp(-max(-30.0, min(30.0, x))))


def mean_amount(amounts):
    """mm a day, the mean of the models; None when too few of them speak."""
    found = [max(0.0, v) for v in amounts if v is not None]
    return average(found) if len(found) >= AMOUNT_MODELS else None
