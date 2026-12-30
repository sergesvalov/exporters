#!/usr/bin/env python3
"""Prometheus exporter for the weather at one place (Paphos, Cyprus by default), read-only.

Free sources without API keys, each polled on its own schedule:
  forecast     Open-Meteo forecast API: current conditions (15-minute model data), the next
               FORECAST_HOURS hours and FORECAST_DAYS days, sunrise and sunset;
  air_quality  Open-Meteo air quality API: European AQI, PM10, PM2.5, dust, ozone, NO2;
  metar        the METAR of a nearby airport (aviationweather.gov): what the instruments measure;
  models       the next days by three models: how far they disagree, and what our own forecast is made of;
  lessons      once a day: what the models promised for the last months against the reports of the airport nearby;
  official     the official forecast of the national weather service through WMO World Weather;
  warnings     official weather warnings from MeteoAlarm (Atom feed of one country).
Model and station readings share metric names and differ by the `source` label (model / station),
so both fit on one graph. Every series also has a `location` label. Only the standard library: the
image is plain python:alpine.

The last snapshot of every source is served on /metrics; a source that keeps failing is dropped
after three of its intervals. /health answers 200 while the forecast source is fresh.
/api/weather serves the same data as one JSON document for apps and widgets. With PLACES set,
/api/weather?place=<id> does so for other places too: they are fetched when somebody asks, and have
no metrics.

Settings: environment variables (see README.md): PORT (9878), LISTEN_ADDRESS, LOCATION_NAME,
LATITUDE, LONGITUDE, TIMEZONE, FORECAST_DAYS, FORECAST_HOURS, METAR_STATION, WMO_CITY_ID,
AIR_STATION, METEOALARM_COUNTRY, METEOALARM_AREAS, AIR_QUALITY, <SOURCE>_SECONDS, REQUEST_TIMEOUT; `off` turns a
source off. Each may also come from a JSON file named by CONFIG_FILE (keys in lower case); the
environment wins.
"""
import base64
import bisect
import csv
import io
import gzip
import html
import json
import math
import os
import random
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
import xml.etree.ElementTree as ET
import zlib
from array import array
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from zoneinfo import ZoneInfo

__version__ = "1.31.0"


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


# --- Builders: API response -> metrics -------------------------------------------------------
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


def build_forecast(m, data):
    cur = data.get("current") or {}
    model = {"source": "model"}
    m.add("weather_temperature_celsius", cur.get("temperature_2m"), model, H["temperature"])
    m.add("weather_apparent_temperature_celsius", cur.get("apparent_temperature"), model,
          "Apparent (feels-like) temperature, degrees Celsius.")
    m.add("weather_dew_point_celsius", cur.get("dew_point_2m"), model, H["dew_point"])
    m.add("weather_relative_humidity_ratio", scaled(cur.get("relative_humidity_2m"), 0.01), model, H["humidity"])
    m.add("weather_pressure_msl_hpa", cur.get("pressure_msl"), model, H["pressure"])
    m.add("weather_wind_speed_meters_per_second", cur.get("wind_speed_10m"), model, H["wind"])
    m.add("weather_wind_gust_meters_per_second", cur.get("wind_gusts_10m"), model, H["gust"])
    m.add("weather_wind_direction_degrees", cur.get("wind_direction_10m"), model, H["direction"])
    m.add("weather_cloud_cover_ratio", scaled(cur.get("cloud_cover"), 0.01), model, H["clouds"])
    m.add("weather_precipitation_mm", cur.get("precipitation"), model,
          "Precipitation during the current model interval (15 minutes), mm.")
    m.add("weather_code", cur.get("weather_code"), model, "WMO weather interpretation code (0 clear ... 99 thunderstorm with hail).")
    m.add("weather_uv_index", cur.get("uv_index"), model, "UV index.")
    m.add("weather_is_day", cur.get("is_day"), model, "1 between sunrise and sunset.")
    m.add("weather_observation_timestamp_seconds", local_ts(cur.get("time"), data.get("utc_offset_seconds")), model,
          "Time the current values are valid for.")

    hourly = data.get("hourly") or {}
    for field, name, help_, factor in (
            ("temperature_2m", "temperature_celsius", "Forecast temperature, degrees Celsius.", 1),
            ("precipitation", "precipitation_mm", "Forecast precipitation during the hour, mm.", 1),
            ("precipitation_probability", "precipitation_probability_ratio", "Forecast probability of precipitation (0-1).", 0.01),
            ("wind_gusts_10m", "wind_gust_meters_per_second", "Forecast wind gusts, metres per second.", 1)):
        for i, v in enumerate(hourly.get(field) or []):
            m.add("weather_forecast_hourly_" + name, scaled(v, factor), {"hours_ahead": str(i)},
                  help_ + " hours_ahead 0 is the current hour.")

    daily = data.get("daily") or {}
    off = data.get("utc_offset_seconds")
    for field, name, help_, factor in (
            ("temperature_2m_max", "temperature_max_celsius", "Forecast maximum temperature of the day, degrees Celsius.", 1),
            ("temperature_2m_min", "temperature_min_celsius", "Forecast minimum temperature of the day, degrees Celsius.", 1),
            ("precipitation_sum", "precipitation_mm", "Forecast precipitation of the day, mm.", 1),
            ("precipitation_probability_max", "precipitation_probability_ratio", "Highest hourly probability of precipitation of the day (0-1).", 0.01),
            ("wind_speed_10m_max", "wind_speed_max_meters_per_second", "Forecast maximum wind speed of the day, metres per second.", 1),
            ("wind_gusts_10m_max", "wind_gust_max_meters_per_second", "Forecast maximum wind gusts of the day, metres per second.", 1),
            ("uv_index_max", "uv_index_max", "Forecast maximum UV index of the day.", 1),
            ("weather_code", "code", "Forecast WMO weather code of the day.", 1),
            ("daylight_duration", "daylight_seconds", "Daylight duration, seconds.", 1)):
        for i, v in enumerate(daily.get(field) or []):
            m.add("weather_forecast_daily_" + name, scaled(v, factor), {"day": str(i)}, help_ + " day 0 is today.")
    for field, name in (("sunrise", "sunrise"), ("sunset", "sunset")):
        for i, v in enumerate(daily.get(field) or []):
            m.add(f"weather_{name}_timestamp_seconds", local_ts(v, off), {"day": str(i)},
                  f"Time of {name}, Unix seconds; day 0 is today.")


def build_air_quality(m, data):
    cur = data.get("current") or {}
    m.add("weather_air_quality_index", cur.get("european_aqi"), {"scale": "european"},
          "Air quality index (European AQI: 0-20 good ... 100+ extremely poor).")
    for field, what in (("pm10", "PM10"), ("pm2_5", "PM2.5"), ("dust", "Saharan dust"), ("ozone", "Ozone"),
                        ("nitrogen_dioxide", "Nitrogen dioxide")):
        m.add(f"weather_air_{field}_micrograms_per_cubic_meter", cur.get(field), None,
              f"{what} near the ground, micrograms per cubic metre (model).")
    m.add("weather_air_aerosol_optical_depth", cur.get("aerosol_optical_depth"), None,
          "Aerosol optical depth at 550 nm (haze, dust in the whole air column).")


def relative_humidity(temp, dew):
    """From temperature and dew point, Magnus formula (0-1)."""
    if temp is None or dew is None:
        return None
    a, b = 17.625, 243.04
    return round(min(1.0, math.exp(a * dew / (b + dew) - a * temp / (b + temp))), 4)


def metar_visibility(report):
    """Visibility in metres: the 4-digit group of an ICAO METAR (9999 = 10 km or more), CAVOK, or
    the statute miles of the aviationweather.gov JSON ('6+' = 6 or more)."""
    raw = str(report.get("rawOb") or "")
    if " CAVOK " in f" {raw} ":
        return 10000.0
    tokens = raw.split()
    for tok in tokens[3:]:  # after METAR, station, time
        if re.fullmatch(r"\d{4}", tok):
            return 10000.0 if tok == "9999" else float(tok)
        if tok in ("RMK", "TEMPO", "BECMG", "NOSIG"):
            break
    v = number(str(report.get("visib") or "").rstrip("+"))
    return None if v is None else round(v * STATUTE_MILE)


def build_metar(m, reports):
    if not isinstance(reports, list) or not reports:
        raise ValueError(f"no METAR for {METAR_STATION}")
    r = max(reports, key=lambda x: number(x.get("obsTime")) or 0)
    st = {"source": "station"}
    temp, dew = number(r.get("temp")), number(r.get("dewp"))
    m.add("weather_temperature_celsius", temp, st, H["temperature"])
    m.add("weather_dew_point_celsius", dew, st, H["dew_point"])
    m.add("weather_relative_humidity_ratio", relative_humidity(temp, dew), st, H["humidity"])
    m.add("weather_pressure_msl_hpa", r.get("altim"), st, H["pressure"])
    m.add("weather_wind_speed_meters_per_second", scaled(r.get("wspd"), KNOT), st, H["wind"])
    m.add("weather_wind_gust_meters_per_second", scaled(r.get("wgst"), KNOT), st, H["gust"])
    m.add("weather_wind_direction_degrees", r.get("wdir"), st, H["direction"])  # "VRB" is skipped
    clouds = [c for c in r.get("clouds") or [] if isinstance(c, dict)]
    oktas = max([OKTAS.get(str(c.get("cover")).upper(), 0) for c in clouds] or [OKTAS.get(str(r.get("cover")).upper(), 0)])
    m.add("weather_cloud_cover_ratio", oktas / 8, st, H["clouds"])
    ceiling = [number(c.get("base")) for c in clouds if str(c.get("cover")).upper() in ("BKN", "OVC", "OVX")]
    ceiling = [c for c in ceiling if c is not None]
    if ceiling:
        m.add("weather_cloud_ceiling_meters", round(min(ceiling) * FOOT), st,
              "Height of the lowest broken or overcast cloud layer, metres (absent = no ceiling).")
    m.add("weather_visibility_meters", metar_visibility(r), st, "Visibility, metres (10000 = 10 km or more).")
    m.add("weather_observation_timestamp_seconds", r.get("obsTime"), st, "Time the current values are valid for.")
    m.add("weather_metar_info", 1, {"station": str(r.get("icaoId") or METAR_STATION), "name": str(r.get("name") or ""),
                                    "weather": str(r.get("wxString") or ""), "raw": str(r.get("rawOb") or "")},
          "The latest METAR report; weather is the present-weather group (RA rain, TS thunderstorm, ...).")


def build_official(m, data, now=None):
    city = (data or {}).get("city") or {}
    fc = city.get("forecast") or {}
    days = fc.get("forecastDay")
    if not isinstance(days, list):
        raise ValueError("unexpected response: no forecastDay list")
    tz = timezone.utc
    match = re.fullmatch(r"([+-])(\d\d)(\d\d)", str(city.get("timeZone") or ""))
    if match:
        sign = -1 if match.group(1) == "-" else 1
        tz = timezone(sign * timedelta(hours=int(match.group(2)), minutes=int(match.group(3))))
    try:
        issued = datetime.strptime(fc.get("issueDate") or "", "%Y-%m-%d %H:%M:%S").replace(tzinfo=tz).timestamp()
    except ValueError:
        issued = None
    m.add("weather_official_forecast_issued_timestamp_seconds", issued, None,
          "When the national weather service issued the official forecast.")
    today = datetime.fromtimestamp(time.time() if now is None else now, tz).date()
    for d in days:
        try:
            date = datetime.strptime(d.get("forecastDate") or "", "%Y-%m-%d").date()
        except ValueError:
            continue
        day = (date - today).days
        if day < 0:
            continue
        labels = {"day": str(day)}
        m.add("weather_official_forecast_temperature_max_celsius", d.get("maxTemp"), labels,
              "Official forecast maximum temperature, degrees Celsius; day 0 is today.")
        m.add("weather_official_forecast_temperature_min_celsius", d.get("minTemp"), labels,
              "Official forecast minimum temperature, degrees Celsius; day 0 is today.")
        m.add("weather_official_forecast_info", 1, dict(labels, date=date.isoformat(), weather=str(d.get("weather") or ""),
                                                        station=str(city.get("stationName") or city.get("cityName") or "")),
              "Official forecast of the national weather service (through WMO World Weather).")


A = "{http://www.w3.org/2005/Atom}"
CAP = "{urn:oasis:names:tc:emergency:cap:1.2}"


def parse_time(text):
    try:
        return datetime.fromisoformat(str(text).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def warning_level_type(title, severity):
    """'Yellow Rain Warning issued for ...' -> ('yellow', 'rain'); falls back to the CAP severity."""
    m = re.match(r"\s*(yellow|orange|red)\s+(.+?)\s+warning\b", title or "", re.I)
    if m:
        return m.group(1).lower(), m.group(2).lower()
    level = {1: "yellow", 2: "orange", 3: "red"}.get(SEVERITY_LEVELS.get((severity or "").lower()), "yellow")
    return level, ""


def read_warnings(xml_text, now, areas=None, service="meteoalarm"):
    """Warnings in force or announced, as dicts; cancelled, expired and foreign areas are skipped."""
    areas = METEOALARM_AREAS if areas is None else areas
    root = ET.fromstring(xml_text)
    if root.tag != A + "feed":
        raise ValueError("unexpected response: not an Atom feed")
    out = []
    for e in root.findall(A + "entry"):
        area = html.unescape(html.unescape(e.findtext(CAP + "areaDesc") or "")).strip()
        if areas and area.lower() not in areas:
            continue
        if (e.findtext(CAP + "message_type") or "Alert") == "Cancel" or (e.findtext(CAP + "status") or "Actual") != "Actual":
            continue
        onset = parse_time(e.findtext(CAP + "onset") or e.findtext(CAP + "effective"))
        expires = parse_time(e.findtext(CAP + "expires"))
        if expires is not None and expires <= now:
            continue
        level, kind = warning_level_type(html.unescape(e.findtext(A + "title") or ""), e.findtext(CAP + "severity"))
        out.append({"service": service, "area": area, "level": level, "type": kind, "onset": onset, "expires": expires})
    return out


def build_warnings(m, xml_text, now=None):
    now = time.time() if now is None else now
    top = 0
    for w in read_warnings(xml_text, now):
        level, onset, expires = w["level"], w["onset"], w["expires"]
        active = onset is None or onset <= now
        labels = {"area": w["area"], "level": level, "type": w["type"]}
        m.add("weather_warning", 1 if active else 0, labels,
              "Official weather warning (MeteoAlarm): 1 in force now, 0 announced for later.")
        m.add("weather_warning_onset_timestamp_seconds", onset, labels, "When the warning starts.")
        m.add("weather_warning_expires_timestamp_seconds", expires, labels, "When the warning ends.")
        if active:
            top = max(top, LEVELS[level])
    m.add("weather_warning_max_level", top, None,
          "Highest warning level in force: 0 none, 1 yellow, 2 orange, 3 red.")


# --- JSON for apps: /api/weather ---------------------------------------------------------------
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


CURRENT = {"temperature_2m": "temperature", "apparent_temperature": "apparent_temperature",
           "relative_humidity_2m": "humidity", "dew_point_2m": "dew_point", "precipitation": "precipitation",
           "weather_code": "code", "cloud_cover": "cloud_cover", "pressure_msl": "pressure",
           "wind_speed_10m": "wind_speed", "wind_direction_10m": "wind_direction", "wind_gusts_10m": "wind_gust",
           "uv_index": "uv_index", "is_day": "is_day"}
HOURLY = {"temperature_2m": "temperature", "relative_humidity_2m": "humidity", "apparent_temperature": "apparent_temperature",
          "precipitation": "precipitation", "precipitation_probability": "precipitation_probability",
          "weather_code": "code", "wind_speed_10m": "wind_speed", "wind_gusts_10m": "wind_gust",
          "uv_index": "uv_index", "is_day": "is_day", "snowfall": "snowfall", "snow_depth": "snow_depth"}  # cm in the hour, m on the ground
DAILY = {"temperature_2m_max": "temperature_max", "temperature_2m_min": "temperature_min",
         "precipitation_sum": "precipitation", "precipitation_probability_max": "precipitation_probability",
         "wind_speed_10m_max": "wind_speed", "wind_gusts_10m_max": "wind_gust", "uv_index_max": "uv_index",
         "weather_code": "code", "snowfall_sum": "snowfall"}
PAST_HOURS = 72  # the forecast also brings the hours just gone: did snow fall at night, did it thaw, how much the walls have cooled
THAW_HOURS = 18
# A flat without heating at 8:00 by the mean outside of the last 72 hours; two rooms in Paphos, two winters, usual mistake 0.6 degrees.
FLAT_SLOPE, FLAT_BASE, FLAT_DAY = 0.6, 11.2, 2  # by the middle of the day the rooms were 2 degrees warmer


OF_THE_HOUR_BEFORE = ("precipitation", "precipitation_probability", "snowfall", "wind_gusts_10m")


def hours_by_start(hourly):
    """Open-Meteo stamps sums, chances and gusts with the end of their hour, here an hour is named by its start: 14:00 is
    14:00-15:00. The code speaks of the hour before when it is precipitation, of the moment when it is sky or fog.
    The last hour is left out: the values that belong to it are not there."""
    if not hourly or not hourly.get("time"):
        return hourly
    out = {k: v[1:] if k in OF_THE_HOUR_BEFORE else v[:-1] for k, v in hourly.items()}
    if "weather_code" in hourly:
        codes = hourly["weather_code"]
        out["weather_code"] = [after if after is None or after >= 51 or now is None or now >= 51 else now for now, after in zip(codes, codes[1:])]
    return out


def read_forecast(text):
    """The past hours apart: everybody else counts the hours from now."""
    data = json.loads(text)
    hourly = data["hourly"] = hours_by_start(data.get("hourly") or {})
    gone = max(0, len(hourly.get("time") or []) - FORECAST_HOURS)
    if gone:
        data["past_hourly"] = {k: v[:gone] for k, v in hourly.items()}
        data["hourly"] = {k: v[gone:] for k, v in hourly.items()}
    return data


def json_past_hours(block):
    """`snow_before`: cm of snow in the last 12 hours; `thaw_before`: it was wet above zero in the last THAW_HOURS. None = not known."""
    if not block:
        return {"snow_before": None, "thaw_before": None}
    rows = [{k: number(block[k][i]) for k in ("temperature_2m", "precipitation", "snowfall", "snow_depth")} for i in range(len(block["time"]))]
    return {"snow_before": round(sum(h["snowfall"] or 0 for h in rows[-12:]), 1),
            "thaw_before": any((h["temperature_2m"] or 0) >= 1 and ((h["precipitation"] or 0) >= 0.2 or (h["snow_depth"] or 0) >= 0.01) for h in rows[-THAW_HOURS:])}


def flat_temperature(data, offset):
    """How warm a flat without heating is, degrees: `day` in the middle of this day, `morning` at the next 8:00. None = hours are missing."""
    rows = [h for part in ("past_hourly", "hourly") for h in json_rows(data.get(part), {"temperature_2m": "temperature"}, offset, "time") if h["time"] is not None]
    if not data.get("past_hourly") or not data.get("hourly") or not data["hourly"].get("time"):
        return None
    start = local_ts(data["hourly"]["time"][0], offset)
    eight = start + (8 * 3600 - (start + (offset or 0)) % 86400) % 86400

    def at(when):
        found = [h["temperature"] for h in rows if when - 72 * 3600 <= h["time"] < when and h["temperature"] is not None]
        return FLAT_SLOPE * sum(found) / 72 + FLAT_BASE if len(found) == 72 else None
    day, morning = at(start), at(eight)
    return None if day is None or morning is None else {"day": round(day + FLAT_DAY, 1), "morning": round(morning, 1)}


def json_rows(block, names, offset, time_key):
    """Open-Meteo column arrays -> a list of rows with a Unix time each."""
    block = block or {}
    rows = []
    for i, when in enumerate(block.get("time") or []):
        row = {time_key: when if time_key == "date" else local_ts(when, offset)}
        for field, key in names.items():
            column = block.get(field) or []
            row[key] = number(column[i]) if i < len(column) else None
        for field in ("sunrise", "sunset") if time_key == "date" else ():
            column = block.get(field) or []
            row[field] = local_ts(column[i], offset) if i < len(column) else None
        rows.append(row)
    return rows


def json_forecast(data):
    offset, cur = data.get("utc_offset_seconds"), data.get("current") or {}
    current = {"time": local_ts(cur.get("time"), offset)}
    current.update({key: number(cur.get(field)) for field, key in CURRENT.items()})
    return {"current": current,
            "hourly": json_rows(data.get("hourly"), HOURLY, offset, "time"),
            "daily": json_rows(data.get("daily"), DAILY, offset, "date"),
            "minutes": json_minutes(data.get("minutely_15"), offset),
            "flat": flat_temperature(data, offset),
            **json_past_hours(data.get("past_hourly"))}


def json_models(data):
    """The highest temperature of every day by the models: `low`, `high`, and `sure`: false when they disagree. A constant
    difference (a shore, a slope) is no doubt, so the usual one of the days before is taken off as well."""
    daily = data.get("daily") or {}
    columns = [c for c in ([number(v) for v in daily.get(f"temperature_2m_max_{m}") or []] for m in COMPARED) if c]
    days = daily.get("time") or []

    def values(i):
        return [c[i] if i < len(c) else None for c in columns]
    past = [v for v in map(values, range(min(COMPARED_PAST, len(days)))) if len(v) > 1 and None not in v]
    usual = [sum(v[k] - sum(v) / len(v) for v in past) / len(past) if past else 0 for k in range(len(columns))]
    out = []
    for i in range(COMPARED_PAST, len(days)):
        found = [(v, v - usual[k]) for k, v in enumerate(values(i)) if v is not None]
        if len(found) > 1:
            apart = min(max(x) - min(x) for x in zip(*found))
            out.append({"date": days[i], "low": min(v for v, _ in found), "high": max(v for v, _ in found), "sure": apart < DISAGREE})
    return {"spread": out or None}


def json_minutes(block, offset):
    """Precipitation by the quarter of an hour. Open-Meteo sums the preceding 15 minutes, here `time` is the start."""
    rows = json_rows(block, {"precipitation": "precipitation", "weather_code": "code"}, offset, "time")
    return [dict(row, time=row["time"] - 900) for row in rows if row["time"] is not None]


def json_marine(data):
    """Hours of the nearest sea cell; those without a wave height (land, a small bay) are left out."""
    rows = json_rows(data.get("hourly"), {"wave_height": "wave", "sea_surface_temperature": "temperature"}, data.get("utc_offset_seconds"), "time")
    return {"sea": [row for row in rows if row["time"] is not None and row["wave"] is not None] or None}


AIR_DAILY = {"european_aqi": "aqi", "pm10": "pm10", "pm2_5": "pm2_5", "dust": "dust"}
POLLEN = ("alder", "birch", "grass", "mugwort", "olive", "ragweed")  # grains per cubic metre, Europe only


def daily_max(hourly, field):
    """Highest hourly value of every local date."""
    out = {}
    for when, value in zip(hourly.get("time") or [], hourly.get(field) or []):
        value = number(value)
        if value is not None:
            out[when[:10]] = max(value, out.get(when[:10], value))
    return out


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


def daily_mean(hourly, field):
    """Mean of every local date with most of its hours."""
    days = {}
    for when, value in zip(hourly.get("time") or [], hourly.get(field) or []):
        if number(value) is not None:
            days.setdefault(when[:10], []).append(number(value))
    return {d: round(sum(v) / len(v), 1) for d, v in days.items() if len(v) >= 18}


def json_air_quality(data):
    v = Values()
    build_air_quality(v, data)
    air = v.pick({"weather_air_quality_index": "aqi",
                  **{f"weather_air_{f}_micrograms_per_cubic_meter": f
                     for f in ("pm10", "pm2_5", "dust", "ozone", "nitrogen_dioxide")}})
    current, hourly = data.get("current") or {}, data.get("hourly") or {}
    air["pollen"] = {k: number(current.get(k + "_pollen")) for k in POLLEN}
    highest = {key: daily_max(hourly, field) for field, key in AIR_DAILY.items()}
    pollen, mean = ({k: of(hourly, k + "_pollen") for k in POLLEN} for of in (daily_max, daily_mean))
    air["days"] = [{"date": d, **{key: highest[key].get(d) for key in highest}, "pollen": {k: pollen[k].get(d) for k in POLLEN},
                    "pollen_mean": {k: mean[k].get(d) for k in POLLEN}}
                   for d in sorted({when[:10] for when in hourly.get("time") or []}) if d >= str(current.get("time") or "")[:10]]
    offset = data.get("utc_offset_seconds")
    air["dust_waves"] = waves(((local_ts(t, offset), number(v)) for t, v in zip(hourly.get("time") or [], hourly.get("dust") or [])), DUST_HIGH)
    air["hours"] = [{"time": local_ts(t, offset), "aqi": column(hourly, "european_aqi", i), "dust": column(hourly, "dust", i),
                     "pollen": {k: v for k in POLLEN if (v := column(hourly, k + "_pollen", i))}}
                    for i, t in enumerate(hourly.get("time") or []) if t[:10] >= str(current.get("time") or "")[:10]][:48]
    return {"air": air}


def column(block, field, i):
    values = block.get(field) or []
    return number(values[i]) if i < len(values) else None


def json_metar(data):
    v = Values()
    build_metar(v, data)
    station = v.pick({"weather_observation_timestamp_seconds": "time", "weather_temperature_celsius": "temperature",
                      "weather_wind_speed_meters_per_second": "wind_speed", "weather_wind_gust_meters_per_second": "wind_gust",
                      "weather_wind_direction_degrees": "wind_direction", "weather_pressure_msl_hpa": "pressure",
                      "weather_visibility_meters": "visibility"})
    info = next(labels for name, _, labels in v.items if name == "weather_metar_info")
    return {"station": {"service": "metar", "id": info["station"], "name": info["name"], **station, "weather": info["weather"]}}


def metar_stations(reports):
    """station id -> its latest measurement."""
    out = {}
    for r in reports:
        try:
            s = json_metar([r])["station"]
        except (StopIteration, ValueError):
            continue
        if s.get("time") and s["time"] > out.get(s["id"], {}).get("time", 0):
            out[s["id"]] = s
    return out


# Present weather of a SYNOP report in the letters of a METAR: by both digits, else by the first one.
SYNOP_WEATHER = {"17": "TS", "4": "FG", "5": "DZ", "6": "RA", "7": "SN", "8": "SHRA", "85": "SHSN", "86": "SHSN", "9": "TSRA", "91": "RA", "92": "RA", "93": "SN", "94": "SN"}


def synop_reports(text):
    """Every measurement from the CSV of ogimet.com: station,year,month,day,hour,minute,report (FM-12 SYNOP)."""
    for line in text.splitlines():
        row = line.split(",", 6)
        if len(row) < 7 or not row[0].isdigit() or "AAXX" not in row[6]:
            continue
        groups = row[6].rstrip("=").split()
        i = groups.index("AAXX")
        at = datetime(*(int(v) for v in row[1:6]), tzinfo=timezone.utc).timestamp()
        body = groups[i + 3:]  # after AAXX, YYGGi and the station number
        found = {"service": "synop", "id": row[0], "time": at, "temperature": None, "wind_speed": None, "pressure": None,
                 "weather": "" if body and groups[i + 3][1:2] in ("2", "5") else None}  # 2 and 5: nothing to report
        if len(body) > 1 and re.fullmatch(r".\d{4}", body[1]):
            found["wind_speed"] = round(int(body[1][3:]) * (1 if groups[i + 1][-1] in "01" else KNOT), 1)
        for g in body[2:]:
            if g == "333":  # section 3 repeats the numbers with another meaning
                break
            if re.fullmatch(r"1[01]\d{3}", g):
                found["temperature"] = int(g[2:]) / 10 * (-1 if g[1] == "1" else 1)
            elif re.fullmatch(r"4\d{4}", g):
                found["pressure"] = int(g[1:]) / 10 + (1000 if g[1] == "0" else 0)
            elif re.fullmatch(r"7\d{4}", g):
                found["weather"] = SYNOP_WEATHER.get(g[1:3], SYNOP_WEATHER.get(g[1], ""))
        if found["temperature"] is not None:
            yield found


def read_synop(text):
    """station id -> its latest measurement."""
    out = {}
    for found in synop_reports(text):
        if found["time"] > out.get(found["id"], {}).get("time", 0):
            out[found["id"]] = found
    return out


def station_sources(stations, clock=time.time):
    """All stations of one network in one request."""
    metar = [s["id"] for s in stations if not s["id"].isdigit()]
    synop = sorted({s["id"][:3] for s in stations if s["id"].isdigit()})  # a whole block of numbers is one small answer
    out = {}
    if metar:
        out["stations_metar"] = (lambda: metar_stations(json.loads(http_get(METAR_URL + "?" + urllib.parse.urlencode(
            {"ids": ",".join(metar), "format": "json"})) or "[]")), no_metrics)
    if synop:
        wanted = {s["id"] for s in stations}

        def ask():
            begin = time.strftime("%Y%m%d%H00", time.gmtime(clock() - 7 * 3600))
            found = read_synop("\n".join(http_get(SYNOP_URL + "?" + urllib.parse.urlencode({"block": s, "begin": begin}), "text/plain, */*") for s in synop))
            return {k: v for k, v in found.items() if k in wanted}
        out["stations_synop"] = (ask, no_metrics)
    return out


def kilometres(a, b):
    east = (a["longitude"] - b["longitude"]) * math.cos(math.radians(a["latitude"]))
    return math.hypot(a["latitude"] - b["latitude"], east) * 111.2


OFFICIAL_MAX_AGE = 48 * 3600


def json_official(data, now):
    v = Values()
    build_official(v, data, now)
    days, issued = {}, None
    for name, value, labels in v.items:
        if name.endswith("_issued_timestamp_seconds"):
            issued = value
            continue
        day = days.setdefault(labels["day"], {"date": None, "weather": "", "temperature_max": None, "temperature_min": None})
        if name.endswith("_info"):
            day.update(date=labels["date"], weather=labels["weather"])
        else:
            day["temperature_max" if "_max_" in name else "temperature_min"] = value
    if not days or issued is not None and now - issued > OFFICIAL_MAX_AGE:  # nothing for today or later, or the service stopped updating: a forecast days old is worse than none
        return {"official": None}
    return {"official": {"service": "wmo", "issued": issued, "days": list(days.values())}}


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


# --- Northern Cyprus: the KKTC Meteoroloji Dairesi publishes its data as HTML tables -----------
KKTC_SKY = {"A": "Fine", "AB": "Mainly Fine", "PB": "Partly Cloudy", "CB": "Cloudy", "HY": "Light Rain", "Y": "Rain",
            "KY": "Heavy Rain", "HSY": "Light Showers", "MSY": "Light Showers", "SY": "Showers", "KSY": "Heavy Showers",
            "GSY": "Thunderstorms", "GGS": "Thunderstorms", "KGY": "Thunderstorms", "KGSY": "Thunderstorms",
            "HKY": "Light Snow", "K": "Snow", "KY-K": "Snow", "SIS": "Fog", "PUS": "Haze", "TOZ": "Dust", "RZG": "Windy"}
KKTC_WEATHER = {k: code for k, v in KKTC_SKY.items() for word, code in (("Rain", "RA"), ("Showers", "SHRA"), ("Thunder", "TSRA"), ("Snow", "SN"), ("Fog", "FG")) if word in v}


def html_rows(page):
    """Table rows of a page as lists of cell texts; an icon counts as the text [name]."""
    out = []
    for row in re.findall(r"<tr\b.*?</tr>", page, re.S | re.I):
        cells = []
        for cell in re.findall(r"<t[hd]\b[^>]*>(.*?)</t[hd]>", row, re.S | re.I):
            icon = re.search(r'ICON/\w+/([\w-]+)\.\w+"', cell)
            text = " ".join(html.unescape(re.sub(r"<[^>]+>", " ", cell)).split())
            cells.append(f"[{icon.group(1)}]" if icon and not text else text)
        out.append(cells)
    return out


def leading_number(text):
    m = re.match(r"-?\d+(?:[.,]\d+)?", text.strip())
    return number(m.group(0).replace(",", ".")) if m else None


def read_kktc_station(page, station):
    """A row of the observations table: station, time (UTC), icon, sky, temperature, humidity, pressure, visibility, wind."""
    for c in html_rows(page):
        if len(c) >= 9 and c[0] == station:
            at = datetime.strptime(c[1], "%d.%m.%Y %H:%M").replace(tzinfo=timezone.utc).timestamp()
            direction, speed = re.search(r"\((\d+)\)", c[8]), re.search(r"(\d+(?:[.,]\d+)?)\s*kt", c[8])
            sky = leading_number(c[7])
            return {"service": "kktc", "id": station, "name": station, "time": at, "temperature": leading_number(c[4]),
                    "wind_speed": scaled(speed.group(1).replace(",", "."), KNOT) if speed else None, "wind_gust": None,
                    "wind_direction": number(direction.group(1)) if direction else None,
                    "pressure": leading_number(c[6]), "visibility": None if sky is None else sky * 1000,
                    "weather": KKTC_WEATHER.get(c[2].strip("[]"), "")}
    raise ValueError(f"no station {station} on the page")


def read_kktc_warnings(page):
    """The ticker of current warnings on every page of the site: plain Turkish text, no level or time."""
    ticker = re.search(r"<marquee\b.*?</marquee>", page, re.S | re.I)
    texts = [" ".join(html.unescape(re.sub(r"<[^>]+>", " ", a)).split())[:200]
             for a in re.findall(r"<a\b[^>]*>(.*?)</a>", ticker.group(0) if ticker else "", re.S | re.I)]
    return [{"service": "kktc", "area": "", "level": "", "type": "", "onset": None, "expires": None, "text": x}
            for x in dict.fromkeys(texts) if x]


LETTERS = {"ru": "[а-яё]", "en": "[a-z]", "el": "[α-ωά-ώ]"}  # an answer in another script is no translation


# Turkish names of Cypriot towns, replaced before translation: the translator knows the usual names and inflects them.
CYPRUS_TOWNS = {"Lefkoşa": "Nicosia", "Girne": "Kyrenia", "Gazimağusa": "Famagusta", "Mağusa": "Famagusta", "İskele": "Trikomo",
                "Güzelyurt": "Morphou", "Lefke": "Lefka", "Dipkarpaz": "Rizokarpaso", "Yeni Erenköy": "Yialousa", "Yenierenköy": "Yialousa"}
CYPRUS_TOWN = re.compile(r"\b(" + "|".join(CYPRUS_TOWNS) + r")\b")


def usual_towns(text, target):
    """Trikomo keeps its Turkish name in Russian: that is how the people living there call it."""
    return CYPRUS_TOWN.sub(lambda m: m[1] if target == "ru" and m[1] == "İskele" else CYPRUS_TOWNS[m[1]], text.replace("GaziMağusa", "Gazimağusa"))


class Translator:
    """Warnings for readers of other languages. Every text is asked for once; without an answer it stays as it is."""

    def __init__(self, fetch=None, clock=time.monotonic):
        self.fetch, self.clock, self.lock = fetch or self.ask, clock, threading.Lock()
        self.known, self.failed = {}, {}

    @staticmethod
    def ask(text, source, target):
        answer = json.loads(http_get(TRANSLATE_URL + "?" + urllib.parse.urlencode({"q": text, "langpair": f"{source}|{target}"})))
        if str(answer.get("responseStatus")) != "200":
            raise ValueError(f"translation refused: {answer.get('responseStatus')}")
        return answer["responseData"]["translatedText"]

    def __call__(self, text, source, target):
        key = (text, target)
        with self.lock:
            if key not in self.known and self.clock() - self.failed.get(key, -1e9) >= 3600:
                try:
                    found = " ".join(html.unescape(self.fetch(usual_towns(text, target) if source == "tr" else text, source, target)).split())[:400]
                    if not re.search(LETTERS[target], found, re.I) or found == text:
                        raise ValueError(f"the answer is not in {target}")
                    self.known[key] = found
                except Exception as e:  # noqa: BLE001 - the original is good enough
                    self.failed[key] = self.clock()
                    log(f"translation failed: {type(e).__name__}: {e}")
                for memory in (self.known, self.failed):
                    while len(memory) > 600:
                        del memory[next(iter(memory))]
            return self.known.get(key)


TRANSLATE = Translator()


def translated(warnings, source, translate=None):
    """text_ru, text_en and text_el beside the text, without the language it is written in."""
    return [{**w, **{f"text_{to}": (translate or TRANSLATE)(w["text"], source, to) if w["text"] else None for to in LETTERS if to != source}}
            for w in warnings]


def read_kktc_forecast(page, town):
    """The three-day table: a header row with the dates, then town and icon, min, max of every day."""
    dates = []
    for c in html_rows(page):
        found = [m.group(0) for m in (re.match(r"\d\d\.\d\d\.\d{4}", x) for x in c) if m]
        if found:
            dates = [datetime.strptime(d, "%d.%m.%Y").date().isoformat() for d in found]
        elif dates and c and c[0] == town and len(c) >= 1 + 3 * len(dates):
            days = [{"date": d, "weather": KKTC_SKY.get(c[1 + 3 * i].strip("[]"), ""),
                     "temperature_min": leading_number(c[2 + 3 * i]), "temperature_max": leading_number(c[3 + 3 * i])}
                    for i, d in enumerate(dates)]
            return {"service": "kktc", "town": town, "issued": None, "days": days}
    raise ValueError(f"no forecast for {town} on the page")


# --- Republic of Cyprus: the government's reference stations, one page for all of them -----------
# European Air Quality Index, bands of 2025 (EEA): upper bounds of the levels, hourly means in ug/m3
EAQI = {"pm2_5": (5, 15, 50, 90, 140), "pm10": (15, 45, 120, 195, 270), "nitrogen_dioxide": (10, 25, 60, 100, 150),
        "ozone": (60, 100, 120, 160, 180), "sulphur_dioxide": (20, 40, 125, 190, 275)}
AIR_LABELS = {"PM₁₀": "pm10", "PM₂.₅": "pm2_5", "O₃": "ozone", "NO₂": "nitrogen_dioxide", "SO₂": "sulphur_dioxide"}
AIR_STATION_MAX_AGE = 3 * 3600


def european_aqi(values):
    """The worst of the pollutants, 20 points a level, as Open-Meteo counts it; None without particles."""
    if values.get("pm2_5") is None and values.get("pm10") is None:
        return None
    worst = 0
    for name, bounds in EAQI.items():
        value = values.get(name)
        if value is None:
            continue
        low = 0
        for level, high in enumerate(bounds):
            if value <= high or high == bounds[-1]:
                worst = max(worst, 20 * level + 20 * (value - low) / (high - low))
                break
            low = high
    return round(worst)


def cyprus_time(text):
    """"25/12/2026 14:00" of the island's clocks -> Unix time; the image has no time zone database."""
    at = datetime.strptime(text, "%d/%m/%Y %H:%M").replace(tzinfo=timezone.utc)

    def last_sunday(month):  # the clocks change at 01:00 UTC
        day = datetime(at.year, month, 31, 1, tzinfo=timezone.utc)
        return day - timedelta(days=(day.weekday() + 1) % 7)
    winter = at - timedelta(hours=2)
    summer = last_sunday(3) <= winter < last_sunday(10)
    return (winter - timedelta(hours=1) if summer else winter).timestamp()


def read_air_station(page, station):
    """Measurements of one station; a pollutant it does not measure is None."""
    for part in page.split("stations-overview-title")[1:]:
        title, _, rest = part.partition("</h4>")
        if html.unescape(title.partition(">")[2]).strip() != station:
            continue
        found = re.findall(r'pollutant-label">\s*([^<:]+):\s*</span>\s*<span class="[^"]*pollutant-value">([^<]*)<', rest)
        # "Not Measured" is no number; an instrument near zero may report a small negative value
        values = {AIR_LABELS[k.strip()]: leading_number(v) for k, v in found if k.strip() in AIR_LABELS}
        values = {k: None if v is None else max(0.0, v) for k, v in values.items()}
        at = re.search(r"Updated on:\s*(\d\d/\d\d/\d{4} \d\d:\d\d)", rest)
        if not at:
            break
        return {"service": "dli", "id": station, "time": cyprus_time(at[1]), "aqi": european_aqi(values),
                **{k: values.get(k) for k in EAQI}}
    raise ValueError(f"no air quality station {station} on the page")


# --- Georgia: the government's stations, one request for a station --------------------------------
GEORGIA_AIR = {"PM2.5": "pm2_5", "PM10": "pm10", "O3": "ozone", "NO2": "nitrogen_dioxide", "SO2": "sulphur_dioxide"}
GEORGIA_ZONE = timezone(timedelta(hours=4))  # no summer time
GEORGIA_MEAN_AHEAD = 6 * 3600


def georgia_air_url(station, now):
    at, hour = datetime.fromtimestamp(now, GEORGIA_ZONE), "%Y-%m-%dT%H:00:00"
    return GEORGIA_AIR_URL + "?" + urllib.parse.urlencode({
        "from_date_time": (at - timedelta(hours=12)).strftime(hour), "to_date_time": (at + timedelta(hours=8)).strftime(hour),
        "station_code": station, "municipality_id": "all", "substance": "all", "format": "json"})


def read_georgia_air(stations, code, name):
    """The portal gives means: particles of 24 hours, ozone of 8 hours, NO2 and SO2 of the hour. A mean needs three
    quarters of its hours, so particles are listed for 6 hours after the last measurement: that is the hour to show."""
    station = next((s for s in stations if s.get("code") == code), None)
    rows = {}
    for e in (station or {}).get("stationequipment_set") or []:
        key = GEORGIA_AIR.get((e.get("substance") or {}).get("name"))
        if key:
            rows[key] = {datetime.fromisoformat(h["date_time"]).replace(tzinfo=GEORGIA_ZONE).timestamp(): max(0.0, v)
                         for h in e.get("data1hour_set") or [] if (v := number(h.get("value"))) is not None}
    particles = [*rows.get("pm2_5", {}), *rows.get("pm10", {})]
    if not particles:
        raise ValueError(f"no measurements of station {code}")
    at = max(particles) - GEORGIA_MEAN_AHEAD

    def latest(key):
        found = [t for t in rows.get(key, {}) if at - AIR_STATION_MAX_AGE < t <= at]
        return round(rows[key][max(found)], 1) if found else None
    values = {k: latest(k) for k in EAQI}
    # daily_mean: the readers say so, and do not look for the hour when dust came or left
    return {"service": "nea_ge", "id": name, "time": at, "aqi": european_aqi(values), **values, "daily_mean": True, "dust_waves": []}


# --- Armenia: airquality.am, the mean of the sensors of a city --------------------------------------
ARMENIA_SENSORS = 10  # fewer do not describe a city


def read_armenia_air(region, name):
    """Particles only: cheap optical sensors, corrected by the site. They do not tell smoke from dust, hence `network`:
    the readers do not take high PM10 for a dust storm."""
    values = {"pm2_5": number(region.get("pm2.5")), "pm10": number(region.get("pm10"))}
    if (number(region.get("station_count")) or 0) < ARMENIA_SENSORS or not region.get("measurement_time") or None in values.values():
        raise ValueError(f"too few sensors in {region.get('slug')}")
    return {"service": "airquality_am", "id": name, "time": datetime.fromisoformat(region["measurement_time"]).timestamp(), "aqi": european_aqi(values),
            **{k: values.get(k) for k in EAQI}, "network": True, "dust_waves": []}


# --- SILAM: the model of the Finnish Meteorological Institute, 0.1 degrees, Europe up to 45 E ------
SILAM = {"cnc_PM2_5": ("pm2_5", 1e9), "cnc_PM10": ("pm10", 1e9),  # kg/m3 -> micrograms
         # the size bins up to 10 micrometres: cnc_dust has the coarser bin too and exceeds PM10
         "cnc_dust_m_30": ("dust", 1e9), "cnc_dust_m1_5": ("dust", 1e9), "cnc_dust_m6_0": ("dust", 1e9),
         "cnc_NO2_gas": ("nitrogen_dioxide", 46.0e6), "cnc_O3_gas": ("ozone", 48.0e6), "cnc_SO2_gas": ("sulphur_dioxide", 64.0e6)}  # mole/m3


# the global run (0.2 degrees) has the surface only; gases and dust per mole of air, 0.02405 m3 at 20 degrees as in the EU rules
SILAM_GLOBAL = {"cnc_PM2_5": ("pm2_5", 1e9), "cnc_PM10": ("pm10", 1e9), "vmr_dust": ("dust", 1e9 / 0.02405),
                "vmr_NO2_gas": ("nitrogen_dioxide", 46.0e6 / 0.02405), "vmr_O3_gas": ("ozone", 48.0e6 / 0.02405),
                "vmr_SO2_gas": ("sulphur_dioxide", 64.0e6 / 0.02405)}


def in_europe(place):
    """Within the European grids of both CAMS (30-72 N, 25 W - 45 E) and SILAM."""
    return 30 < place["latitude"] < 72 and -25 < place["longitude"] < 45


def silam_url(place, now):
    """The lowest layer (its middle is at 12.5 m) from the last local midnight, whatever the zone, for four days."""
    start = datetime.fromtimestamp(now, timezone.utc).replace(minute=0, second=0, microsecond=0)
    day = "%Y-%m-%dT%H:%M:%SZ"
    europe = in_europe(place)
    return (SILAM_URL if europe else SILAM_GLOBAL_URL) + "?" + urllib.parse.urlencode([
        *(("var", v) for v in (SILAM if europe else SILAM_GLOBAL)), *([("vertCoord", 12.5)] if europe else []),
        ("latitude", place["latitude"]), ("longitude", place["longitude"]), ("accept", "csv"),
        ("time_start", (start - timedelta(hours=24)).strftime(day)), ("time_end", (start + timedelta(hours=84)).strftime(day))])


def read_silam(text):
    """CSV -> [(Unix time, {pollutant: micrograms per cubic metre})]"""
    out = []
    for row in csv.DictReader(io.StringIO(text)):
        values = {}
        for column, value in row.items():
            name, factor = {**SILAM_GLOBAL, **SILAM}.get((column or "").split("[")[0], (None, 0))
            value = number(value)
            if name and value is not None and value > -1:  # the fill value is -1e15
                values[name] = values.get(name, 0.0) + max(0.0, value * factor)
        if any((c or "").startswith("vmr_dust") for c in row) and {"dust", "pm10"} <= values.keys():
            values["dust"] = min(values["dust"], values["pm10"])  # the global dust has particles coarser than 10 micrometres too
        if values:
            out.append((parse_time(row["time"]), values))
    if not out:
        raise ValueError("unexpected response: no values")
    return out


def json_silam(hours, now, offset):
    """The same document as of the other models, without pollen; the days are local."""
    at, current = min(hours, key=lambda h: abs(h[0] - now))
    if abs(at - now) > 5400:
        raise ValueError("the forecast does not reach the present hour")
    days = {}
    for when, values in hours:
        date = datetime.fromtimestamp(when + offset, timezone.utc).strftime("%Y-%m-%d")
        days.setdefault(date, []).append({**values, "aqi": european_aqi(values)})
    today = datetime.fromtimestamp(now + offset, timezone.utc).strftime("%Y-%m-%d")

    def highest(rows, key):
        found = [row[key] for row in rows if row.get(key) is not None]
        return round(max(found), 1) if found else None
    return {"aqi": european_aqi(current), **{k: round(v, 1) for k, v in current.items()},
            "dust_waves": waves(((t, v.get("dust")) for t, v in hours), DUST_HIGH),
            "days": [{"date": d, **{k: highest(rows, k) for k in AIR_DAILY.values()}} for d, rows in sorted(days.items()) if d >= today]}


# --- Roshydromet: one feed for all Russia, the dates are in a CAP document of each warning --------
def roshydromet_links(feed, area):
    """[(document address, level)] of the area; the summary reads 'area: event (уровень опасности 1 из 3)'."""
    root = ET.fromstring(feed)
    if root.tag != A + "feed":
        raise ValueError("unexpected response: not an Atom feed")
    out = []
    for e in root.findall(A + "entry"):
        summary, link = e.findtext(A + "summary") or "", e.findtext(A + "id") or ""
        level = re.search(r"опасности (\d)", summary)
        if summary.startswith(area + ":") and link.startswith("https://meteoinfo.ru/"):
            out.append((link, {"2": "orange", "3": "red"}.get(level[1] if level else "", "yellow")))
    return out


def read_roshydromet(document, level):
    """One CAP document -> a warning, or None when it is cancelled or a test."""
    root = ET.fromstring(document)
    info = root.find(CAP + "info")
    if info is None or root.findtext(CAP + "msgType") == "Cancel" or root.findtext(CAP + "status") != "Actual":
        return None
    return {"service": "roshydromet", "area": info.findtext(f"{CAP}area/{CAP}areaDesc") or "", "level": level,
            "type": (info.findtext(CAP + "event") or "").strip().lower(), "text": (info.findtext(CAP + "description") or "").strip(),
            "onset": parse_time(info.findtext(CAP + "onset") or info.findtext(CAP + "effective")),
            "expires": parse_time(info.findtext(CAP + "expires"))}


def prolonged(warnings):
    """The service renews a warning daily by a new document: the same words with overlapping periods are one warning."""
    out = []
    for w in sorted(warnings, key=lambda w: w["onset"] or 0):
        same = next((o for o in out if all(o[k] == w[k] for k in o if k not in ("onset", "expires"))
                     and (o["expires"] is None or (w["onset"] or 0) <= o["expires"])), None)
        if same is None:
            out.append(dict(w))
        else:
            same["expires"] = None if None in (same["expires"], w["expires"]) else max(same["expires"], w["expires"])
    return out


class RoshydrometArea:
    """Warnings of one area; a document never changes, so each is read once."""

    def __init__(self, area):
        self.area, self.documents = area, {}

    def __call__(self):
        links = roshydromet_links(ROSHYDROMET.get(), self.area)
        self.documents = {link: self.documents.get(link) or http_get(link, FEED_ACCEPT) for link, _ in links}
        found = [read_roshydromet(self.documents[link], level) for link, level in links]
        return translated(prolonged([w for w in found if w]), "ru")


# --- Israel: the Meteorological Service publishes its forecasts as XML files, the warnings go through MeteoAlarm ---
IMS_SKY = {"1010": "Sandstorm", "1020": "Thunderstorms", "1060": "Snow", "1070": "Light Snow", "1080": "Sleet", "1140": "Rain",
           "1160": "Fog", "1220": "Partly Cloudy", "1230": "Cloudy", "1250": "Clear", "1260": "Windy", "1510": "Heavy Rain",
           "1520": "Snow", "1530": "Light Rain", "1540": "Light Rain", "1560": "Light Rain", "1570": "Dust"}
IMS_WORST = ("1520", "1510", "1020", "1060", "1140", "1080", "1070", "1010", "1540", "1530", "1560", "1570")  # a day is named after these


def ims_location(document, city):
    root = ET.fromstring(document)
    found = next((x for x in root.iter("Location") if (x.findtext(".//LocationNameEng") or "").strip() == city), None)
    return found, re.sub(r"\s+", " ", root.findtext("Identification/IssueDateTime") or "")


def read_ims_daily(document, city):
    """Days of the official forecast for 15 cities, or None when the city is not among them."""
    found, issued = ims_location(document, city)
    if found is None:
        return None
    days = []
    for unit in found.iter("TimeUnitData"):
        values = {e.findtext("ElementName"): e.findtext("ElementValue") for e in unit.iter("Element")}
        days.append({"date": unit.findtext("Date"), "weather": IMS_SKY.get(values.get("Weather code"), ""),
                     "temperature_min": number(values.get("Minimum temperature")), "temperature_max": number(values.get("Maximum temperature"))})
    return {"service": "ims", "issued": issued, "days": days}


def read_ims_hours(document, city):
    """The same from the forecast of smaller towns: 02, 08, 14 and 20 o'clock, so the night may be a degree colder."""
    found, issued = ims_location(document, city)
    dates = {}
    for f in found.iter("Forecast") if found is not None else ():
        date, _, hour = (f.findtext("ForecastTime") or "").partition(" ")
        temperature = number(f.findtext("Temperature"))
        if temperature is not None:
            dates.setdefault(date, {})[hour[:2]] = (temperature, f.findtext("WeatherCode"))
    days = []
    for date, hours in dates.items():
        if len(hours) < 4:  # the last day is cut
            continue
        codes = [code for _, code in hours.values()]
        code = next((c for c in IMS_WORST if c in codes), hours.get("14", (None, codes[0]))[1])
        days.append({"date": date, "weather": IMS_SKY.get(code, ""), "temperature_min": min(t for t, _ in hours.values()),
                     "temperature_max": max(t for t, _ in hours.values())})
    if not days:
        raise ValueError(f"no forecast for {city} in the file")
    return {"service": "ims", "issued": issued, "days": days}


def ims_forecast(city):
    return read_ims_daily(IMS_DAILY.get(), city) or read_ims_hours(IMS_HOURS.get(), city)


def ims_warnings(document, areas, now):
    """A warning is listed once for every area: the same words and hours are one warning."""
    same = {}
    for w in read_warnings(document, now, areas, "ims"):
        same.setdefault((w["level"], w["type"], w["onset"], w["expires"]), []).append(w)
    return prolonged([{**found[0], "area": ", ".join(dict.fromkeys(w["area"] for w in found))} for found in same.values()])


class SharedPage:
    """One page serves all places of a source: fetched once per interval, whoever asks."""

    def __init__(self, url, seconds, encoding="utf-8"):
        self.url, self.seconds, self.lock, self.at, self.text = url, seconds, threading.Lock(), None, ""
        self.encoding = encoding

    def get(self):
        with self.lock:
            if self.at is None or time.monotonic() - self.at >= self.seconds:
                try:
                    self.text = http_get(self.url, "text/html, " + FEED_ACCEPT, encoding=self.encoding)
                except urllib.error.HTTPError as e:
                    if e.code != 304 or not self.text:  # "not modified": the page we have is the answer
                        raise
                self.at = time.monotonic()
            return self.text


KKTC_STATIONS = SharedPage(KKTC_URL + "sondurumlar/kktc-geneltablo", INTERVALS["kktc_station"] - 60)
KKTC_FORECAST = SharedPage(KKTC_URL + "tahminler/3gundetayli", INTERVALS["kktc_official"] - 60)
ROSHYDROMET = SharedPage(ROSHYDROMET_URL, INTERVALS["roshydromet"] - 60)
IMS_DAILY = SharedPage(IMS_URL + "isr_cities.xml", INTERVALS["official"] - 60, "iso-8859-8")
IMS_HOURS = SharedPage(IMS_URL + "isr_cities_1week_6hr_forecast.xml", INTERVALS["official"] - 60)
IMS_WARNINGS = SharedPage(METEOALARM_URL.format("israel"), INTERVALS["ims"] - 60)
CYPRUS_AIR = SharedPage(CYPRUS_AIR_URL, INTERVALS["air_station"] - 60)


class StationLog:
    """PM10 of the stations by the hour for three days: the page has the last hour only. Kept in memory."""

    def __init__(self):
        self.lock, self.hours = threading.Lock(), {}

    def add(self, reading):
        with self.lock:
            hours = self.hours.setdefault(reading["id"], {})
            if reading.get("pm10") is not None:
                hours[reading["time"]] = reading["pm10"]
            for t in [t for t in hours if t < reading["time"] - 72 * 3600]:
                del hours[t]
            return {**reading, "dust_waves": waves(hours.items(), PM10_HIGH)}


STATION_LOG = StationLog()


def station_reading(station, page=None):
    """The station of a place. The other stations of the page are logged as well: their places may be opened later."""
    page, own = page or CYPRUS_AIR.get(), None
    for name in dict.fromkeys([station, *(str(p["air_station"]) for p in PLACES if p.get("air_station") and not p.get("georgia_station") and not p.get("armenia_city"))]):
        try:
            reading = STATION_LOG.add(read_air_station(page, name))
        except ValueError:
            if name == station:
                raise
            continue
        if name == station:
            own = reading
    return own


def no_metrics(_m, _data):
    pass


def json_part(name, data, now, offset=0):
    if name == "air_silam":
        return {name: json_silam(data, now, offset)}
    if name in ("kktc_station", "kktc_official", "kktc_warnings"):
        return {name.split("_")[1]: data}
    if name in ("roshydromet", "ims"):
        return {}  # Places.document adds the warnings
    if name == "air_global":  # no pollen in the global model
        air = json_air_quality(data)["air"]
        return {name: {**{k: v for k, v in air.items() if k not in ("pollen", "hours")},
                       "days": [{k: v for k, v in d.items() if not k.startswith("pollen")} for d in air["days"]]}}
    if name == "air_station":  # a silent station repeats its last hour
        return {name: data if now - data["time"] < AIR_STATION_MAX_AGE else None}
    if name == "marine":
        return json_marine(data)
    if name == "models":
        return json_models(data)
    if name == "ensemble":
        return {name: read_ensemble(data, now)}
    if name == "lessons":
        return {}  # see own_forecast
    if name == "warnings":
        return {"warnings": read_warnings(data, now)}
    if name == "official":
        return {name: data} if "days" in data else json_official(data, now)
    return {"forecast": json_forecast, "air_quality": json_air_quality, "metar": json_metar}[name](data)


# --- Sources ----------------------------------------------------------------------------------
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


def forecast_url(place=HOME):
    return FORECAST_URL + "?" + urllib.parse.urlencode({
        "latitude": place["latitude"], "longitude": place["longitude"], "timezone": place["timezone"], "wind_speed_unit": "ms",
        "forecast_days": FORECAST_DAYS, "forecast_hours": FORECAST_HOURS + 1, "past_hours": PAST_HOURS,
        "current": "temperature_2m,relative_humidity_2m,apparent_temperature,dew_point_2m,precipitation,weather_code,"
                   "cloud_cover,pressure_msl,wind_speed_10m,wind_direction_10m,wind_gusts_10m,uv_index,is_day",
        "hourly": ",".join(HOURLY),
        "minutely_15": "precipitation,weather_code", "forecast_minutely_15": 16,
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_sum,precipitation_probability_max,"
                 "wind_speed_10m_max,wind_gusts_10m_max,uv_index_max,sunrise,sunset,daylight_duration,snowfall_sum"})


COMPARED = ("ecmwf_ifs025", "gfs_seamless", "icon_seamless")
EXTRA = ("ecmwf_aifs025_single", "ukmo_seamless")  # they help in some places only: the past of the place decides
COMPARED_PAST = 7  # days before today: how the models usually differ here
DISAGREE = 4  # degrees


def models_url(place=HOME):
    return FORECAST_URL + "?" + urllib.parse.urlencode({
        "latitude": place["latitude"], "longitude": place["longitude"], "timezone": place["timezone"], "past_days": COMPARED_PAST,
        "forecast_days": 4, "daily": "temperature_2m_max,temperature_2m_min,precipitation_sum,snowfall_sum", "hourly": "temperature_2m", "models": ",".join((*COMPARED, *EXTRA))})


# --- Ensembles: the same forecast computed dozens of times from slightly different beginnings -------
ENSEMBLES = {"ecmwf": ("ecmwf_ifs025", "ecmwf_ifs025_ensemble"), "icon": ("icon_seamless", "icon_seamless_eps")}  # name -> (asked, answered)
ENSEMBLE_DAYS = 3
ENSEMBLE_WET = (0.2, 1.0)  # mm in the period: a few drops, a rain
ENSEMBLE_MEMBERS = 20  # fewer say nothing about chances


def ensemble_url(place=HOME):
    return ENSEMBLE_URL + "?" + urllib.parse.urlencode({
        "latitude": place["latitude"], "longitude": place["longitude"], "timezone": place["timezone"], "forecast_days": ENSEMBLE_DAYS,
        "hourly": "precipitation", "models": ",".join(asked for asked, _ in ENSEMBLES.values())})


def read_ensemble(data, now):
    """[{time, hours, ecmwf, icon, ecmwf_1mm, icon_1mm}]: the share of the members, %, with rain in the day and in its quarters.
    A period that has begun is left out: its rain is partly known already. An hour is stamped with its end."""
    hourly, offset = data.get("hourly") or {}, data.get("utc_offset_seconds") or 0
    times, out = [local_ts(t, offset) for t in hourly.get("time") or []], []
    members = {name: [v for k, v in hourly.items() if k.startswith("precipitation") and k.endswith("_" + answered)] for name, (_, answered) in ENSEMBLES.items()}
    for hours in (24, 6):
        for first in range(0, len(times) - hours, hours):
            if times[first] is None or times[first] < now:
                continue
            row = {}
            for name, columns in members.items():
                sums = [sum(part) for c in columns if None not in (part := c[first + 1:first + hours + 1]) and len(part) == hours]
                if len(sums) >= ENSEMBLE_MEMBERS:
                    for ending, wet in zip(("", "_1mm"), ENSEMBLE_WET):
                        row[name + ending] = round(100 * sum(mm >= wet for mm in sums) / len(sums))
            if row:
                out.append({"time": int(times[first]), "hours": hours, **row})
    return out


# --- Our own forecast: several models, each without its usual mistake at the station nearby --------
LEARN_FROM = ("best_match", *COMPARED)  # best_match is the forecast of Open-Meteo itself
TEAMS = (LEARN_FROM, (*LEARN_FROM, EXTRA[0]), (*LEARN_FROM, *EXTRA))
LEARN_DAYS = 120  # rain is rare: it needs a long period
ARCHIVE_URL = "https://archive-api.open-meteo.com/v1/archive"
ARCHIVE_HOURLY = ("temperature_2m", "relative_humidity_2m", "precipitation", "weather_code", "cloud_cover", "wind_speed_10m", "wind_gusts_10m")
LEARN_RADIUS = 20  # km from the place to the thermometer
RAIN_RADIUS = 30  # km to the airport whose reports of rain are counted: the habits of a model are alike farther than the temperature
FULL_DAY, FULL_DAY_SYNOP = 20, 7  # hours with a report in a day; many stations report once in three hours
USUAL_DAYS = 30  # the usual mistake changes with the season
FIRST_DAYS = 21  # nothing is said before
CHECKED_DAYS = 30  # and nothing is shown until so many days have been checked
BETTER = 0.1  # shown only when it is wrong by a tenth (and by 0.1 degrees) less than Open-Meteo
WET = 1  # mm a day: the model promises rain
CHANCE_STEPS = (0, 5, 15, 30, 50, 70, 90, 101)  # %: chances alike are counted together
CHANCE_PERIODS = {"hour": (1, 10), "half": (12, 4), "day": (24, 4)}  # hours; and as many cases more in which the forecast was right as it is
CHANCE_FIRST = 30  # days
CHANCE_DRY = 15  # %: when it "rains" more often than that on dry days, the airport counts single snowflakes, which are no weather for people
CHANCE_BETTER = 0.95  # the counted chance is shown when its error (Brier) has been this much smaller
AMOUNT_MODELS = 4  # the rain of a day is the mean of so many models at least
AMOUNT_TRACE = 0.03  # mm: below it one amount is as good as another
FRESH_HOURS = 6  # what the thermometer has just shown says something about so many hours ahead
FRESH_PROOF = 3  # and has to have been useful in the first of them
FRESH_CASES = 100
FRESH_TRUST = 0.9  # it is learnt from the forecasts of the day before, today's are fresher and less wrong
FRESH_ODD = 10  # degrees: such a difference is a broken reading
RAIN_CASES = 10  # days with the same promise
SNOWY = 1  # cm a day: the model promises snow
SNOW = re.compile("SN|SG|PL")
RAIN = re.compile("RA|DZ|SN|TS|SG|PL|GR|GS|UP")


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


def thermometers(place):
    """Whose temperature teaches, the best first: the one named in `learn`, the nearest airport within LEARN_RADIUS (it reports every hour), the nearest weather station."""
    named = next((s for s in STATIONS if str(s["id"]) == place.get("learn")), None)
    return [named] if named else [s for s in (nearest(place, LEARN_RADIUS, False), nearest(place, LEARN_RADIUS, True)) if s]


def nearest(place, radius, synop):
    found = [s for s in STATIONS if str(s["id"]).isdigit() is synop and s.get("country", "") == country_of(place["id"]) and kilometres(place, s) <= radius]
    return min(found, key=lambda s: kilometres(place, s), default=None)


def past_forecasts_url(station, zone, days=LEARN_DAYS):
    """For the airport itself, not for the town: the difference between the two places is not a mistake."""
    return PAST_FORECASTS_URL + "?" + urllib.parse.urlencode({
        "latitude": station["latitude"], "longitude": station["longitude"], "timezone": zone, "past_days": days, "forecast_days": 1,
        "hourly": "temperature_2m_previous_day1,precipitation_previous_day1,snowfall_previous_day1", "models": ",".join((*LEARN_FROM, *EXTRA))})


def past_chances_url(station, zone, days=LEARN_DAYS):
    return PAST_FORECASTS_URL + "?" + urllib.parse.urlencode({
        "latitude": station["latitude"], "longitude": station["longitude"], "timezone": zone, "past_days": days, "forecast_days": 1, "hourly": "precipitation_probability"})


def past_synop(station, now, days=LEARN_DAYS):
    """The same as read_past_metar; what fell is not known: None."""
    first, last = (time.strftime("%Y%m%d%H00", time.gmtime(t)) for t in (now - (days + 1) * DAY, now))
    text = http_get(SYNOP_URL + "?" + urllib.parse.urlencode({"block": station["id"], "begin": first, "end": last}), "text/plain, */*", 60)
    return {time.strftime("%Y-%m-%d %H:%M", time.gmtime(r["time"])): [r["temperature"], None] for r in synop_reports(text) if r["id"] == str(station["id"])}


def past_metar_url(station, now, days=LEARN_DAYS):
    first, last = (time.gmtime(now + DAY * d) for d in (-days - 1, 1))
    return PAST_METAR_URL + "?" + urllib.parse.urlencode({
        "station": station["id"], "data": ["tmpc", "wxcodes"], "tz": "Etc/UTC", "format": "onlycomma", "latlon": "no", "missing": "M", "trace": "T", "report_type": [3, 4],
        "year1": first.tm_year, "month1": first.tm_mon, "day1": first.tm_mday, "year2": last.tm_year, "month2": last.tm_mon, "day2": last.tm_mday}, doseq=True)


def read_past_metar(text):
    """UTC time -> [temperature, weather] of every report."""
    return {row["valid"]: [number(row["tmpc"]), "" if row.get("wxcodes") in (None, "M") else row["wxcodes"]]
            for row in csv.DictReader(io.StringIO(text)) if number(row.get("tmpc")) is not None}


def days_seen(reports, zone):
    """local date -> (lowest, highest, was there rain or snow, was there snow); the days with a gap are left out."""
    days = {}
    for at, temp, weather in local_reports(reports, zone):
        days.setdefault(at.date().isoformat(), []).append((at.hour, temp, *(bool(kind.search(re.sub(r"\bVC\w+", "", weather or ""))) for kind in (RAIN, SNOW))))
    return {d: (min(h[1] for h in x), max(h[1] for h in x), any(h[2] for h in x), any(h[3] for h in x)) for d, x in days.items() if len({h for h, *_ in x}) >= FULL_DAY}


def local_reports(reports, zone):
    zone = ZoneInfo(zone)
    for when, (temp, weather) in reports.items():
        yield datetime.strptime(when, "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc).astimezone(zone), temp, weather


def hours_seen(reports, zone):
    """local date -> {hour: temperature of the report nearest to it}."""
    best = {}
    for at, temp, _ in local_reports(reports, zone):
        hour = (at + timedelta(minutes=30)).replace(minute=0, second=0)
        key, off = (hour.date().isoformat(), hour.hour), abs((at - hour).total_seconds())
        if key not in best or off < best[key][0]:
            best[key] = off, temp
    out = {}
    for (date, hour), (_, temp) in best.items():
        out.setdefault(date, {})[hour] = temp
    return out


class Past:
    """What was promised for the airports and what they saw. The sources are asked for the whole period once, then for the last days;
    everything is kept in DATA_DIR and never thrown away. The archives of reports get one request at a time."""

    def __init__(self, clock=time.time, pause=5):
        self.clock, self.pause, self.lock, self.memory = clock, pause, threading.Lock(), {}

    def get(self, station, zone):
        """(forecasts, reports) of the last LEARN_DAYS: {"hourly": ...} and {UTC time: [temperature, weather]}."""
        name = f"stations/{station['id']}.json.gz"
        with self.lock:
            now = self.clock()
            known = (read_kept(name) if DATA_DIR else self.memory.get(name)) or {"metar": {}, "forecast": {}}
            recent = min(max(known[k], default="") for k in known) >= time.strftime("%Y-%m-%d", time.gmtime(now - 5 * DAY))
            last = known["forecast"][max(known["forecast"])] if recent else {}
            whole = "probability" in last and all(f"temperature_2m_previous_day1_{m}" in last for m in EXTRA)  # older versions kept less
            days = 7 if whole else LEARN_DAYS
            try:
                metar = (past_synop(station, now, days) if str(station["id"]).isdigit() else
                         read_past_metar(http_get(past_metar_url(station, now, days), "text/csv, text/plain", 60)))
                time.sleep(self.pause)
                hourly = json.loads(http_get(past_forecasts_url(station, zone, days), timeout=60)).get("hourly") or {}
                chance = json.loads(http_get(past_chances_url(station, zone, days), timeout=60)).get("hourly") or {}
                hourly["probability"] = [dict(zip(chance.get("time") or [], chance.get("precipitation_probability") or [])).get(t) for t in hourly.get("time") or []]
            except OSError as e:
                if not recent:
                    raise
                log(f"past days of {station['id']}: {type(e).__name__}: {e}, the kept ones are used")
            else:
                names = [k for k in hourly if k != "time"]
                fresh = {t: {k: hourly[k][i] for k in names} for i, t in enumerate(hourly.get("time") or [])}
                known = {"metar": {**known["metar"], **metar}, "forecast": {**known["forecast"], **fresh}}
                if DATA_DIR:
                    keep(name, known)
                else:
                    self.memory[name] = known
        since = time.strftime("%Y-%m-%d", time.gmtime(now - LEARN_DAYS * DAY))
        times = sorted(t for t in known["forecast"] if t >= since)
        names = dict.fromkeys(k for t in times for k in known["forecast"][t])
        return ({"hourly": {"time": times, **{k: [known["forecast"][t].get(k) for t in times] for k in names}}},
                {t: v for t, v in known["metar"].items() if t >= since})


PAST = Past()


class Years:
    """The past years of ARCHIVE_PLACES by the hour, a file for a year. Fetched once, slowly, while the limit of Open-Meteo is free."""

    def __init__(self, places, clock=time.time):
        self.places, self.clock, self.failed = places, clock, {}

    @staticmethod
    def name(place, year):
        return f"years/{place}/{year}.json.gz"

    def wanted(self):
        """[(place, year)] still to fetch; a year is final a week after its end."""
        last = time.gmtime(self.clock() - 7 * DAY).tm_year - 1
        found = [(p, y) for p in self.places for y in range(last, last - ARCHIVE_YEARS, -1) if not os.path.exists(os.path.join(DATA_DIR, self.name(p["id"], y)))]
        return sorted(found, key=lambda x: self.failed.get((x[0]["id"], x[1]), 0))  # one that fails does not hold the others

    def years(self, place):
        folder = os.path.join(DATA_DIR, "years", place)
        return sorted(int(f[:4]) for f in os.listdir(folder) if f.endswith(".json.gz")) if DATA_DIR and os.path.isdir(folder) else []

    def step(self):
        """Fetches one year. False = nothing is left or it is not the time."""
        found = self.wanted()
        if not found or HOSTS.used("open-meteo.com") > QUOTA_ARCHIVE:
            return False
        place, year = found[0]
        self.failed[place["id"], year] = self.failed.get((place["id"], year), 0) + 1  # forgotten once the file is there
        hourly = json.loads(http_get(archive_url(place, year), timeout=60))["hourly"]
        if len(hourly["time"]) < 8760 or None in hourly["temperature_2m"]:
            raise ValueError(f"{year} of {place['id']} is not complete")
        keep(self.name(place["id"], year), {"place": place["id"], "year": year, "timezone": place["timezone"], "hourly": hourly})
        return True

    def run(self):
        while True:
            try:
                pause = 60 if self.step() else 3600
            except Exception as e:  # the archive must not stop the exporter
                log(f"archive: {type(e).__name__}: {e}")
                pause = 3600
            time.sleep(pause)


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
RADAR_LEARN_DAYS = 120  # the rule and the check read only these: all of them would fill the memory
RADAR_PROMISE = 30  # minutes from the picture: a warning is given when the rain is nearer. With 45 a third of the warnings was right, with 30 a half, and as many rains were caught
RADAR_END_REACH = 80  # km from the radar: farther the picture is too coarse to tell where a rain ends
RADAR_END_QUIET = 30  # minutes without rain that make an end: a shorter gap is only a pause
RADAR_END_CASES, RADAR_END_RIGHT = 20, 0.6  # after so many promises of an end at least this share must have come true, otherwise none is given
RADAR_RULES = [(early, close) for close in (15, 10, 20) for early in (0, 10, 20)]  # minutes the rain is expected sooner; km: a farther rain is no reason for a warning yet
RADAR_ECHO_SHARE, RADAR_ECHO_TIMES, RADAR_ECHO_DAYS = 0.05, 5, 2  # a cell is a hill when it is "wet" in so many of the pictures without rain, on several days
RADAR_ECHO_LEARN_DAYS = 30
RADAR_RAINS = 10  # and as many warnings: before that the first rule is kept
RADAR_LEARN_SECONDS = 6 * 3600
RADAR_GRACE = 30  # minutes: the airport reports only twice an hour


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


def ground_echoes(pictures):
    """Cells of hills and masts: they answer the radar also when there is no rain around. pictures: [(time, grid)]."""
    found, quiet = {}, 0
    for at, grid in pictures:
        wet = wet_cells(grid)
        if len(wet) < RADAR_FEW:
            quiet += 1
            for cell in wet:
                found.setdefault(cell, []).append(at // DAY)
    return {cell for cell, days in found.items() if len(days) >= max(RADAR_ECHO_TIMES, RADAR_ECHO_SHARE * quiet) and len(set(days)) >= RADAR_ECHO_DAYS}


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


def ends_score(rows):
    """How often a promised end came true, by the later pictures: {"said", "right"}. A place counts once in two hours."""
    waiting, last, said, right = [], {}, 0, 0
    for at, _, points, *_ in rows:
        for task in waiting:
            when, point, seen = task
            if point in points and 27 * 60 <= at - when <= 50 * 60:
                seen.append(points[point][1] == 0)
        for when, _, seen in [t for t in waiting if at - t[0] > 50 * 60]:
            if len(seen) > 1:
                said, right = said + 1, right + (not any(seen))
        waiting = [t for t in waiting if at - t[0] <= 50 * 60]
        for point, found in points.items():
            if len(found) > 3 and found[3] and at - last.get(point, -math.inf) >= 7200:
                last[point] = at
                waiting.append((at, point, []))
    return {"said": said, "right": right}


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
        self.rule, self.learnt_at, self.ends = RADAR_RULES[0], -math.inf, {"said": 0, "right": 0}
        self.echoes, self.echoes_at = {r: set() for r in RADARS}, -math.inf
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

    def learn_echoes(self):
        """Every six hours, from the kept pictures; every new map goes to radar/echoes.jsonl, for whoever learns from the raw pictures later."""
        if not DATA_DIR or self.clock() - self.echoes_at < RADAR_LEARN_SECONDS:
            return
        self.echoes_at = self.clock()
        for radar in RADARS:
            found = ground_echoes((at, zlib.decompress(base64.b64decode(grid))) for at, grid in self.rows(radar, ".grids.jsonl.gz", RADAR_ECHO_LEARN_DAYS))
            if found != self.echoes[radar]:
                self.echoes[radar] = found
                os.makedirs(os.path.join(DATA_DIR, "radar"), exist_ok=True)
                with open(os.path.join(DATA_DIR, "radar", "echoes.jsonl"), "a", encoding="utf-8") as f:
                    f.write(json.dumps({"time": int(self.echoes_at), "radar": radar, "cells": sorted(found)}, separators=(",", ":")) + "\n")

    def add(self, radar, at, raw):
        self.learn_echoes()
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
        self.learn()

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

    def rows(self, radar, ending=".points.jsonl.gz", days=RADAR_LEARN_DAYS):
        """What was expected (or the pictures) in the last days, oldest first; a broken line ends its day."""
        folder, first = os.path.join(DATA_DIR, "radar", radar), time.strftime("%Y-%m-%d", time.gmtime(self.clock() - days * DAY))
        for name in sorted(os.listdir(folder)) if os.path.isdir(folder) else []:
            if name.endswith(ending) and name[:10] >= first:
                try:
                    with gzip.open(os.path.join(folder, name), "rt", encoding="utf-8") as f:
                        yield from map(json.loads, f)
                except (OSError, EOFError, ValueError, zlib.error) as e:
                    log(f"radar: {name}: {type(e).__name__}: {e}")

    def check(self):
        """How the expectations over the airports came true, from their own reports."""
        out = {}
        for point, expected, seen in self.cases():
            out[point] = {name: radar_score([(at, radar_expected(rule, m, k)) for at, _, m, k in expected], seen) for name, rule in (("moving_here", (0, math.inf)), ("and_close", RADAR_RULES[0]))}
        return out

    def cases(self):
        """[(what was expected, what was seen)] of the airports."""
        for radar in RADARS:
            rows = list(self.rows(radar))
            for point in self.points[radar]:
                kept = read_kept(f"stations/{point}.json.gz")
                if kept and rows:
                    yield (point, [(at, *points[point][:3]) for at, _, points, *_ in rows if point in points],
                           [(int(datetime.strptime(t, "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc).timestamp()), rained(w or "")) for t, (_, w) in sorted(kept["metar"].items())])

    def learn(self):
        """Every six hours the rule that has caught the most rains is chosen anew."""
        if self.clock() - self.learnt_at >= RADAR_LEARN_SECONDS:
            self.learnt_at = self.clock()
            self.rule = radar_rule([c[1:] for c in self.cases()])
            found = [ends_score(self.rows(radar)) for radar in RADARS]
            self.ends = {k: sum(s[k] for s in found) for k in ("said", "right")}

    def place(self, place_id):
        """What the radar sees around a place, None = nothing is known about it."""
        with self.lock:
            found = [{"time": s["time"], **s["points"][place_id]} for s in self.state.values() if place_id in s["points"]]
            found += [self.others[place_id]] if place_id in self.others else []
        p = next((p for p in found if self.clock() - p["time"] <= RADAR_SILENT), found[0] if found else None)
        proven = self.ends["said"] < RADAR_END_CASES or self.ends["right"] >= RADAR_END_RIGHT * self.ends["said"]
        return p and {**p, "minutes": radar_expected(self.rule, p["minutes"], p["nearest_km"]), "ends_in": p["ends_in"] if proven else None}

    def document(self):
        with self.lock:
            state = dict(self.state)
        return {"radars": state, "check": self.check(), "ends": self.ends, "promise_minutes": RADAR_PROMISE, "rule": {"minutes_sooner": self.rule[0], "close_km": self.rule[1]}, "echoes": {r: sorted(cells) for r, cells in self.echoes.items()}}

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


def rained(weather):
    return bool(RAIN.search(re.sub(r"\bVC\w+", "", weather)))


def radar_expected(rule, minutes, nearest_km):
    """Minutes until the rain by the rule (sooner, close). Rain that comes from farther than `close` km is later than any warning: on its way half of it goes out or passes by."""
    early, close = rule
    if not minutes:
        return minutes
    minutes = max(5, minutes - early)
    return minutes if nearest_km is None or nearest_km <= close else max(minutes, RADAR_PROMISE + 1)


def radar_rule(cases):
    """The best of RADAR_RULES for the airports together. To miss a rain is worse than to warn in vain, but at least every second warning
    has to be right (or as many as by the first rule, when that was worse)."""
    def total(rule):
        found = [s for expected, seen in cases if (s := radar_score([(at, radar_expected(rule, m, k)) for at, _, m, k in expected], seen))]
        return {k: sum(s[k] for s in found) for k in ("warnings", "right", "rains", "caught")}
    first = total(RADAR_RULES[0])
    if first["rains"] < RADAR_RAINS or first["warnings"] < RADAR_RAINS:
        return RADAR_RULES[0]
    share = lambda t: t["right"] / t["warnings"]  # noqa: E731
    least = min(0.5, share(first))
    found = {r: total(r) for r in RADAR_RULES}
    return max((r for r, t in found.items() if t["warnings"] and share(t) >= least), key=lambda r: (found[r]["caught"], share(found[r])))


def radar_score(expected, seen):
    """expected: [(time, minutes)], seen: [(time, rain)] of the airport, both in order. A warning is right when the airport
    reports rain before the promised time plus RADAR_GRACE; after a warning the next one counts two hours later. A rain is a report with
    it after an hour without; only the time the radar was watched counts."""
    grace, warnings, right = RADAR_GRACE * 60, [], 0
    if not expected or not seen:
        return None
    until, times = seen[-1][0], [t for t, _ in seen]
    for at, minutes in expected:
        if not minutes or minutes > RADAR_PROMISE or warnings and at - warnings[-1][0] < 7200:
            continue
        end = at + minutes * 60 + grace
        i = bisect.bisect_right(times, at)
        if end > until or i == 0 or seen[i - 1][1]:  # not known yet, or it rains already
            continue
        warnings.append((at, minutes))
        right += any(rain for t, rain in seen[i:] if t <= end)
    looked, rains, caught, ahead = [t for t, _ in expected], 0, 0, []
    for i, (t, rain) in enumerate(seen):
        if not rain or any(r for s, r in seen[max(0, i - 6):i] if t - s <= 3700):
            continue
        k = bisect.bisect_left(looked, t)
        if not k or t - looked[k - 1] > 2700:
            continue
        rains += 1
        first = [at for at, minutes in warnings if t - (RADAR_PROMISE + RADAR_GRACE) * 60 <= at < t]
        if first:
            caught += 1
            ahead.append((t - first[0]) / 60)
    return {"warnings": len(warnings), "right": right, "rains": rains, "caught": caught,
            "minutes_ahead": round(sum(ahead) / len(ahead)) if ahead else None, "since": expected[0][0]}


def archive_url(place, year):
    return ARCHIVE_URL + "?" + urllib.parse.urlencode({
        "latitude": place["latitude"], "longitude": place["longitude"], "timezone": place["timezone"], "wind_speed_unit": "ms",
        "start_date": f"{year}-01-01", "end_date": f"{year}-12-31", "hourly": ",".join(ARCHIVE_HOURLY)})


def average(values):
    return sum(values) / len(values)


def lessons(forecasts, seen, station="", hours=None, sparse=False):
    """{station, days, error, open_meteo, models: {model: [[usual mistake, weight] of the lowest, of the highest]}, hours, rain: {models that promised it: [came, days]}, snow: the same}.
    `models` is None unless our forecast has been closer than Open-Meteo: every day is checked by what was known before it.
    `seen`: days_seen; `hours`: hours_seen; `sparse`: the station reports once in three hours, both sides are taken at its hours."""
    hourly, promised, snow = forecasts.get("hourly") or {}, {}, {}
    for model in (*LEARN_FROM, *EXTRA):
        for i, when in enumerate(hourly.get("time") or []):
            temp, rain = (column(hourly, f"{k}_previous_day1_{model}", i) for k in ("temperature_2m", "precipitation"))
            if temp is not None:
                promised.setdefault(when[:10], {}).setdefault(model, {})[int(when[11:13])] = temp, rain or 0
            fell = column(hourly, f"snowfall_previous_day1_{model}", i)
            if fell is not None:
                snow.setdefault(when[:10], {}).setdefault(model, []).append(fell)
    if sparse:
        seen = {d: (min(h.values()), max(h.values()), None, None) for d, h in (hours or {}).items() if len(h) >= FULL_DAY_SYNOP}
    days = [d for d in sorted(promised) if d in seen and all(len(promised[d].get(m, ())) >= 23 for m in LEARN_FROM)]
    out = {"station": station, "days": max(0, len(days) - FIRST_DAYS), "error": None, "open_meteo": None, "models": None, "hours": None, "fresh": None, "rain": {}, "snow": {}}
    for d in days if not sparse else ():
        n = str(sum(sum(r for _, r in promised[d][m].values()) >= WET for m in LEARN_FROM))
        came, all_days = out["rain"].get(n, [0, 0])
        out["rain"][n] = [came + seen[d][2], all_days + 1]
        if all(len(snow.get(d, {}).get(m, ())) >= 23 for m in LEARN_FROM):
            n = str(sum(sum(snow[d][m]) >= SNOWY for m in LEARN_FROM))
            came, all_days = out["snow"].get(n, [0, 0])
            out["snow"][n] = [came + seen[d][3], all_days + 1]
    if out["days"] < CHECKED_DAYS:
        return out

    def edges(team):
        """(our mistakes, those of Open-Meteo, what is learnt) for the lowest and the highest of the day."""
        ours, theirs, learnt = [], [], {m: [] for m in team}
        for edge, pick in ((0, min), (1, max)):
            miss = {m: [pick(t for h, (t, _) in promised[d][m].items() if not sparse or h in hours[d]) - seen[d][edge] for d in days] for m in team}

            def usual(end):
                found = {}
                for m, v in miss.items():
                    last = v[max(0, end - USUAL_DAYS):end]
                    bias = average(last)
                    found[m] = [round(bias, 2), weight(x - bias for x in last)]
                return found
            for i in range(FIRST_DAYS, len(days)):
                known = usual(i)
                ours.append(abs(sum(w * (miss[m][i] - b) for m, (b, w) in known.items()) / sum(w for _, w in known.values())))
                theirs.append(abs(miss["best_match"][i]))
            for m, v in usual(len(days)).items():
                learnt[m].append(v)
        return average(ours), average(theirs), learnt
    teams = [t for t in TEAMS if all(len(promised[d].get(m, ())) >= 23 for d in days for m in t)]
    (ours, theirs, learnt), team = min(((edges(t), t) for t in teams), key=lambda x: x[0][0])
    out.update(error=round(ours, 2), open_meteo=round(theirs, 2))
    by_hour, out["fresh"] = hour_lessons(promised, hours or {}, days, team)
    if theirs - ours >= BETTER * max(1, theirs):
        out["models"], out["hours"] = learnt, by_hour
    return out


def weight(misses):
    """The less a model is wrong, the more it is listened to."""
    return round(1 / max(average([abs(x) for x in misses]), 0.2) ** 2, 3)


HOUR_CASES = 15  # so many cases with the mistake of the whole day are added to those of the hour


def usual_hours(days):
    """[{hour: mistake}] of one model -> ([usual mistake of each of 24 hours], weight). The hours beside count too: some stations report once in three hours."""
    whole = average([x for d in days for x in d.values()])
    bias = []
    for hour in range(24):
        found = [d[h] for d in days for h in ((hour - 1) % 24, hour, (hour + 1) % 24) if h in d]
        bias.append(round((sum(found) + HOUR_CASES * whole) / (len(found) + HOUR_CASES), 2))
    return bias, weight(x - bias[h] for d in days for h, x in d.items())


def hour_lessons(promised, hours, days, team):
    """({error, open_meteo, models: {model: [[24 usual mistakes], weight]}} of the temperature by the hour, None when it has not been closer;
    {own, model: fresh_weights} of our forecast and of Open-Meteo)."""
    miss = {m: [{h: promised[d][m][h][0] - t for h, t in hours.get(d, {}).items() if h in promised[d][m]} for d in days] for m in team}
    kept = [i for i in range(len(days)) if miss["best_match"][i] and all(miss[m][i].keys() == miss["best_match"][i].keys() for m in team)]
    ours, theirs = {}, {}
    for n in range(FIRST_DAYS, len(kept)):
        midnight = datetime.fromisoformat(days[kept[n]]).toordinal() * 24
        known = {m: usual_hours([miss[m][i] for i in kept[max(0, n - USUAL_DAYS):n]]) for m in team}
        for h, x in miss["best_match"][kept[n]].items():
            ours[midnight + h] = sum(w * (miss[m][kept[n]][h] - b[h]) for m, (b, w) in known.items()) / sum(w for _, w in known.values())
            theirs[midnight + h] = x
    if len(kept) < FIRST_DAYS + CHECKED_DAYS:
        return None, None
    fresh = {"own": fresh_weights(ours), "model": fresh_weights(theirs)}
    our, their = (average([abs(x) for x in v.values()]) for v in (ours, theirs))
    if their - our < BETTER * max(1, their):
        return None, fresh
    return {"error": round(our, 2), "open_meteo": round(their, 2),
            "models": {m: usual_hours([miss[m][i] for i in kept[-USUAL_DAYS:]]) for m in team}}, fresh


# --- The next hours: a forecast that is wrong now is wrong the same way for a while -----------------------------
def fresh_weights(misses):
    """{hour: mistake} -> which part of the mistake of now is still there in 1..FRESH_HOURS hours; None unless taking it off has helped.
    Learnt on the older half, checked on the newer one."""
    times = sorted(misses)
    if not times:
        return None
    middle = times[len(times) // 2]

    def part(pairs):
        return max(0.0, min(1.0, sum(x * y for x, y in pairs) / (sum(x * x for x, _ in pairs) or 1)))
    found, before, after = {0: 1.0}, [], []
    for ahead in range(1, FRESH_HOURS + 1):
        pairs = [(t, misses[t], misses[t + ahead]) for t in times if t + ahead in misses]
        old, new = [p[1:] for p in pairs if p[0] < middle], [p[1:] for p in pairs if p[0] >= middle]
        if len(old) < FRESH_CASES or len(new) < FRESH_CASES:
            continue  # a station may report once in three hours
        found[ahead] = min(FRESH_TRUST * part([p[1:] for p in pairs]), *found.values())
        if ahead <= FRESH_PROOF:
            w = FRESH_TRUST * part(old)
            before += [abs(y) for _, y in new]
            after += [abs(y - w * x) for x, y in new]
    if not before or average(after) > (1 - BETTER) * average(before):
        return None
    known = sorted(found.items())
    return [round(along(known, ahead), 2) for ahead in range(1, FRESH_HOURS + 1)]


def along(points, x):
    """The value at x between the points along a straight line, at the ends that of the end."""
    if x <= points[0][0]:
        return points[0][1]
    for (x0, y0), (x1, y1) in zip(points, points[1:]):
        if x <= x1:
            return y0 + (y1 - y0) * (x - x0) / (x1 - x0)
    return points[-1][1]


def fresh_hours(fresh, stations):
    """[{time, temperature}] of the next hours without the mistake the thermometer has just shown; [] = nothing to say.
    fresh: {station, weights, hours} of build_api, the hours just gone are there too."""
    seen = next((s for s in stations if s["id"] == fresh["station"] and s.get("temperature") is not None and s.get("time")), None)
    said = [(h["time"], h["temperature"]) for h in fresh["hours"] if h["temperature"] is not None]
    if not seen or not said or not said[0][0] <= seen["time"] <= said[-1][0]:
        return []
    miss = seen["temperature"] - along(said, seen["time"])
    if abs(miss) > FRESH_ODD:
        return []
    weights = [*enumerate(fresh["weights"], 1), (FRESH_HOURS + 1, 0)]
    ahead = [(t, v, (t - seen["time"]) / 3600) for t, v in said]
    return [{"time": t, "temperature": round(v + miss * along(weights, h), 1)} for t, v, h in ahead if -1 < h < FRESH_HOURS + 1]


# --- The chance of rain as it has been: "90 %" of a model is not ninety cases of a hundred ----------------------
def chance_table(cases, more):
    """[(chance of the model, did it rain)] -> [[chance of the model, how often it rained, %]], never falling."""
    out, top = [], 0
    for low, high in zip(CHANCE_STEPS, CHANCE_STEPS[1:]):
        found = [(p, y) for p, y in cases if low <= p < high]
        if found:
            mean = average([p for p, _ in found])
            top = max(top, 100 * (sum(y for _, y in found) + more * mean / 100) / (len(found) + more))
            out.append([round(mean, 1), round(top, 1)])
    return out


def amount_curve(cases):
    """[(mm a day, did it rain)] -> (a, b) of the chance 1 / (1 + exp(-(a + b * ln(mm)))): a smooth curve needs fewer days than steps do.
    None when it never or always rained, or when more rain promised does not mean rain more often."""
    if len({bool(y) for _, y in cases}) < 2:
        return None
    a = b = 0.0
    points = [(math.log(mm + AMOUNT_TRACE), y) for mm, y in cases]
    for _ in range(25):  # Newton; the small pull of b to zero keeps it finite when the models were never wrong
        ga, gb, aa, ab, bb = 0.0, -0.5 * b, 1e-6, 0.0, 0.5
        for x, y in points:
            p = logistic(a + b * x)
            w = p * (1 - p)
            ga, gb, aa, ab, bb = ga + y - p, gb + (y - p) * x, aa + w, ab + w * x, bb + w * x * x
        det = aa * bb - ab * ab
        a, b = a + (bb * ga - ab * gb) / det, b + (aa * gb - ab * ga) / det
    return (round(a, 3), round(b, 3)) if b > 0 else None


def logistic(x):
    return 1 / (1 + math.exp(-max(-30.0, min(30.0, x))))


def chance_by_amount(curve, mm):
    """%, None without a curve or an amount."""
    return None if not curve or mm is None else round(100 * logistic(curve[0] + curve[1] * math.log(mm + AMOUNT_TRACE)))


def mean_amount(amounts):
    """mm a day, the mean of the models; None when too few of them speak."""
    found = [max(0.0, v) for v in amounts if v is not None]
    return average(found) if len(found) >= AMOUNT_MODELS else None


def chance_of(table, chance):
    """The counted chance, %, between the steps along a straight line."""
    return None if chance is None or not table else round(along(table, chance))


def chance_lessons(hourly, reports, zone):
    """{hour, half, day: table}: for an hour, for half a day and for a day; None where counting has not been better than the model itself.
    amount: the curve of the day by the rain of all the models, None where it has not been better still."""
    said, seen, amounts = {}, {}, {}
    for i, when in enumerate(hourly.get("time") or []):
        for m in (*LEARN_FROM, *EXTRA):
            mm = column(hourly, f"precipitation_previous_day1_{m}", i)
            if mm is not None:
                amounts.setdefault(when[:10], {}).setdefault(m, []).append(mm)
    amounts = {d: mean_amount([sum(v) for v in x.values() if len(v) >= 23]) for d, x in amounts.items()}
    for when, p in zip(hourly.get("time") or [], hourly.get("probability") or []):
        if p is not None:  # stamped with the end of its hour
            at = datetime.strptime(when, "%Y-%m-%dT%H:%M") - timedelta(hours=1)
            said[at.date().isoformat(), at.hour] = p
    for at, _, weather in local_reports(reports, zone):
        key = at.date().isoformat(), at.hour
        seen[key] = seen.get(key, False) or rained(weather or "")
    out = {}
    for name, (length, more) in CHANCE_PERIODS.items():
        parts = {}
        for key in sorted(said.keys() & seen.keys()):
            parts.setdefault((key[0], key[1] // length), []).append(key)
        cases = [(part[0], max(said[k] for k in keys), any(seen[k] for k in keys)) for part, keys in parts.items() if len(keys) >= length * FULL_DAY / 24]
        dates = sorted({d for d, *_ in cases})
        raw, counted, table, together, curve = [], [], [], [], None
        rained_on = [(d, amounts[d], y) for d, _, y in cases if name == "day" and amounts.get(d) is not None]
        for i, date in enumerate(dates[CHANCE_FIRST:]):
            if i % 7 == 0:
                table = chance_table([(p, y) for d, p, y in cases if d < date], more)
                past = [(mm, y) for d, mm, y in rained_on if d < date]
                curve = amount_curve(past) if len(past) >= CHANCE_FIRST else None
            for _, p, y in (c for c in cases if c[0] == date):
                raw.append((p / 100 - y) ** 2)
                counted.append((chance_of(table, p) / 100 - y) ** 2)
                if curve and amounts.get(date) is not None:
                    together.append((chance_by_amount(curve, amounts[date]) / 100 - y) ** 2)
        whole = chance_table([c[1:] for c in cases], more)
        proven = len(dates) >= CHANCE_FIRST + CHECKED_DAYS and sum(counted) < CHANCE_BETTER * sum(raw)
        out[name] = whole if proven and whole[0][1] <= CHANCE_DRY else None
        if name == "day":
            out["amount"] = None
            if len(dates) >= CHANCE_FIRST + CHECKED_DAYS and len(together) == len(raw):
                shown = sum(counted) if out["day"] else sum(raw)  # what people would see otherwise
                curve = amount_curve([c[1:] for c in rained_on])
                if curve and sum(together) < CHANCE_BETTER * shown and chance_by_amount(curve, 0) <= CHANCE_DRY:
                    out["amount"] = curve
    return out


def rain_chances(tables, hourly, daily, models=None, offset=0):
    """Puts the counted chances beside those of the model: `chance` of the hour, `chance_half` when it is the wettest hour of several, `chance` of the day.
    models: the days of the other models, for the curve of amounts."""
    models = models or {}
    rows_ = {date: i for i, date in enumerate(models.get("time") or [])}
    for h in hourly:
        h["chance"], h["chance_half"] = (chance_of(tables.get(k), h["precipitation_probability"]) for k in ("hour", "half"))
    for d in daily[:CHANCE_DAYS]:
        i = rows_.get(d.get("date"))
        mm = None if i is None else mean_amount([d.get("precipitation"), *(column(models, f"precipitation_sum_{m}", i) for m in (*COMPARED, *EXTRA))])
        by_amount = chance_by_amount(tables.get("amount"), mm)
        d["chance"] = chance_of(tables.get("day"), d["precipitation_probability"])
        if by_amount is not None:  # a day is not drier than its wettest hour, counted from another forecast
            d["chance"] = max(by_amount, *(h["chance"] or 0 for h in hourly if h.get("time") and local_date_of(h["time"], offset) == d["date"]), 0)


def local_date_of(when, offset):
    return time.strftime("%Y-%m-%d", time.gmtime(when + offset))


CHANCE_DAYS = 4  # a promise for a later day comes true less often than the counted ones


def own_hours(learnt, models, hourly, offset):
    """[{time, temperature}] of our forecast by the hour; empty when it is not better there."""
    if not learnt:
        return []
    at = {local_ts(t, offset): i for i, t in enumerate(models.get("time") or [])}
    out = []
    for row in hourly:
        i, hour = at.get(row["time"]), int((row["time"] + offset) // 3600 % 24)
        said = {"best_match": row["temperature"], **{m: None if i is None else column(models, f"temperature_2m_{m}", i) for m in (*COMPARED, *EXTRA)}}
        found = [(said[m] - bias[hour], w) for m, (bias, w) in learnt["models"].items() if said.get(m) is not None]
        if len(found) >= 3:
            out.append({"time": row["time"], "temperature": round(sum(v * w for v, w in found) / sum(w for _, w in found), 1)})
    return out


def own_forecast(learnt, models, daily, hourly=(), offset=0):
    """{own, rain_check, snow_check}: the days of our forecast, and how often it rained or snowed when as many models promised it."""
    days = models.get("daily") or {}
    rows_ = {d["date"]: d for d in daily}
    own, checks = [], {"rain": [], "snow": []}
    for i, date in enumerate(days.get("time") or []):
        if date not in rows_:
            continue
        def of(key, name):
            return {"best_match": number(rows_[date].get(key)), **{m: column(days, f"{name}_{m}", i) for m in (*COMPARED, *EXTRA)}}
        if learnt["models"]:
            edges = []
            for edge, key, name in ((0, "temperature_min", "temperature_2m_min"), (1, "temperature_max", "temperature_2m_max")):
                found = [(v - learnt["models"][m][edge][0], learnt["models"][m][edge][1]) for m, v in of(key, name).items() if v is not None and m in learnt["models"]]
                edges.append(round(sum(v * w for v, w in found) / sum(w for _, w in found), 1) if len(found) >= 3 else None)
            if None not in edges and edges[0] <= edges[1]:
                own.append({"date": date, "temperature_min": edges[0], "temperature_max": edges[1]})
        for kind, key, name, enough in (("rain", "precipitation", "precipitation_sum", WET), ("snow", "snowfall", "snowfall_sum", SNOWY)):
            found = [v for m, v in of(key, name).items() if v is not None and m in LEARN_FROM]
            n = sum(v >= enough for v in found)
            came, all_days = learnt[kind].get(str(n), [0, 0])
            if len(found) == len(LEARN_FROM) and all_days >= RAIN_CASES and (n or kind == "rain"):
                checks[kind].append({"date": date, "models": n, "of": len(found), "came": came, "days": all_days})
    return {"own": {**{k: learnt[k] for k in ("station", "days", "error", "open_meteo")}, "list": own, "hours": own_hours(learnt.get("hours"), models.get("hourly") or {}, hourly, offset)} if own else None, "rain_check": checks["rain"] or None, "snow_check": checks["snow"] or None}


def fresh_basis(learnt, models, past, out, offset):
    """{fresh: {station, weights, hours}} for Places.document, which knows the thermometers; {} when taking off the mistake of now has not helped here."""
    ours = bool((out["own"] or {}).get("hours"))
    weights = (learnt.get("fresh") or {}).get("own" if ours else "model")
    if not weights:
        return {}
    gone = [{"time": h["time"], "temperature": h["temperature"]} for h in json_rows(past, {"temperature_2m": "temperature"}, offset, "time")]
    rows = gone[-FRESH_HOURS - 1:] + [{"time": h["time"], "temperature": h["temperature"]} for h in out["hourly"][:FRESH_HOURS + 2]]
    return {"fresh": {"station": learnt["station"], "weights": weights, "hours": own_hours(learnt["hours"], models.get("hourly") or {}, rows, offset) if ours else rows}}


def fetch_lessons(place, stations, airport):
    """stations: whose temperature teaches - the next one only when the one before has no full days (an airport closed at night); airport: whose rain, or None."""
    zone, out, read = place["timezone"], {**lessons({}, {}), "chances": {}, "seen": None}, {}

    def learn(s):
        if s["id"] not in read:
            forecasts, reports = PAST.get(s, zone)
            sparse = str(s["id"]).isdigit()
            seen = {} if sparse else days_seen(reports, zone)
            read[s["id"]] = lessons(forecasts, seen, s["id"], hours_seen(reports, zone), sparse), None if sparse else seen, forecasts, reports
        return read[s["id"]]
    if airport:
        found, _, forecasts, reports = learn(airport)
        out.update(rain=found["rain"], snow=found["snow"], chances=chance_lessons(forecasts["hourly"], reports, zone))
    for s in stations:
        found, seen, *_ = learn(s)
        out.update({k: found[k] for k in ("station", "days", "error", "open_meteo", "models", "hours", "fresh")}, seen=seen)
        if found["days"]:
            break
    return out


def marine_url(place=HOME):
    latitude, longitude = place.get("sea_point") or (place["latitude"], place["longitude"])  # the nearest sea may be behind a cape or on the other coast
    return MARINE_URL + "?" + urllib.parse.urlencode({
        "latitude": latitude, "longitude": longitude, "timezone": place["timezone"],
        "cell_selection": "sea", "forecast_hours": 36, "hourly": "wave_height,sea_surface_temperature"})


def air_quality_url(place=HOME, model="auto"):
    """Model: auto (over Europe the CAMS regional ensemble, 0.1 degrees) or cams_global (0.4 degrees)."""
    return AIR_QUALITY_URL + "?" + urllib.parse.urlencode({
        "domains": model,
        "latitude": place["latitude"], "longitude": place["longitude"], "timezone": place["timezone"],
        "past_days": 1,  # a dust wave that began yesterday has its start
        "forecast_days": 4, "hourly": ",".join([*AIR_DAILY, *(k + "_pollen" for k in POLLEN)]),
        "current": ",".join(["european_aqi,pm10,pm2_5,dust,ozone,nitrogen_dioxide,aerosol_optical_depth",
                             *(k + "_pollen" for k in POLLEN)])})


HISTORY = {"temperature_2m": "temperature", "relative_humidity_2m": "humidity", "precipitation": "precipitation",
           "wind_speed_10m": "wind_speed", "wind_gusts_10m": "wind_gust"}
HISTORY_AIR = {"european_aqi": "aqi", "dust": "dust"}


def history_url(base, names, place=HOME):
    return base + "?" + urllib.parse.urlencode({
        "latitude": place["latitude"], "longitude": place["longitude"], "timezone": place["timezone"], "wind_speed_unit": "ms",
        "past_days": HISTORY_DAYS, "forecast_days": 2, "hourly": ",".join(names)})


def json_history(weather, air, now):
    """Hours that have already begun, oldest first; `air` may be None. `date` is the local date of the hour."""
    def rows(data, names):
        hourly = (data or {}).get("hourly") or {}
        hourly = hours_by_start(hourly) if names is HISTORY else hourly
        found = json_rows(hourly, names, (data or {}).get("utc_offset_seconds"), "time")
        return [dict(row, date=when[:10]) for row, when in zip(found, hourly.get("time") or [])
                if row["time"] is not None and row["time"] <= now]
    by_time = {row["time"]: row for row in rows(air, HISTORY_AIR)}
    empty = dict.fromkeys(HISTORY_AIR.values())
    return [{**empty, **by_time.get(row["time"], {}), **row} for row in rows(weather, HISTORY)]


def fetch_history(place):
    """(forecast answer, air quality answer or None): the air is optional, the weather is not."""
    with ThreadPoolExecutor(2) as pool:
        weather = pool.submit(http_get, history_url(FORECAST_URL, HISTORY, place))
        air = pool.submit(http_get, history_url(AIR_QUALITY_URL, HISTORY_AIR, place)) if AIR_QUALITY else None
        try:
            air = json.loads(air.result()) if air else None
        except Exception as e:  # noqa: BLE001 - any failure of the optional part
            log(f"air quality history: {e}")
            air = None
        return json.loads(weather.result()), air


def sources(place=HOME, warnings=True):
    """name -> (fetch() -> raw data, build(metrics, data)) for the enabled sources."""
    out = {"forecast": (lambda: read_forecast(http_get(forecast_url(place))), build_forecast),
           "models": (lambda: json.loads(http_get(models_url(place))), no_metrics),
           "ensemble": (lambda: json.loads(http_get(ensemble_url(place))), no_metrics)}
    stations, airport = thermometers(place), nearest(place, RAIN_RADIUS, False)
    if stations or airport:
        out["lessons"] = (lambda: fetch_lessons(place, stations, airport), no_metrics)
    if AIR_QUALITY:
        out["air_quality"] = (lambda: json.loads(http_get(air_quality_url(place))), build_air_quality)
        if in_europe(place):  # elsewhere air_quality is the global model itself
            out["air_global"] = (lambda: json.loads(http_get(air_quality_url(place, "cams_global"))), no_metrics)
        out["air_silam"] = (lambda: read_silam(http_get(silam_url(place, time.time()), "text/csv, text/plain", 60)), no_metrics)
    if place["sea"]:
        out["marine"] = (lambda: json.loads(http_get(marine_url(place))), no_metrics)
    if place["metar"]:
        out["metar"] = (lambda: json.loads(http_get(METAR_URL + "?" + urllib.parse.urlencode(
            {"ids": place["metar"], "format": "json"})) or "[]"), build_metar)
    if place["wmo_city"]:
        out["official"] = (lambda: json.loads(http_get(WMO_URL.format(urllib.parse.quote(place["wmo_city"])))), build_official)
    if place["kktc_station"]:
        out["kktc_station"] = (lambda: read_kktc_station(KKTC_STATIONS.get(), place["kktc_station"]), no_metrics)
    if place["kktc_forecast"]:
        out["kktc_official"] = (lambda: read_kktc_forecast(KKTC_FORECAST.get(), place["kktc_forecast"]), no_metrics)
    if place["roshydromet_area"]:
        out["roshydromet"] = (RoshydrometArea(place["roshydromet_area"]), no_metrics)
    if place["ims_city"]:
        out["official"] = (lambda: ims_forecast(place["ims_city"]), no_metrics)
    if place["ims_areas"]:
        out["ims"] = (lambda: ims_warnings(IMS_WARNINGS.get(), place["ims_areas"], time.time()), no_metrics)
    if place["georgia_station"]:
        out["air_station"] = (lambda: read_georgia_air(json.loads(http_get(georgia_air_url(place["georgia_station"], time.time()))),
                                                       place["georgia_station"], place["air_station"]), no_metrics)
    elif place["armenia_city"]:
        out["air_station"] = (lambda: read_armenia_air(json.loads(http_get(ARMENIA_AIR_URL.format(urllib.parse.quote(place["armenia_city"])))),
                                                       place["air_station"]), no_metrics)
    elif place["air_station"]:
        out["air_station"] = (lambda: station_reading(place["air_station"]), no_metrics)
    if METEOALARM_COUNTRY and warnings:
        # MeteoAlarm answers 406 to a bare "application/atom+xml" or "application/xml"
        out["warnings"] = (lambda: http_get(METEOALARM_URL.format(urllib.parse.quote(METEOALARM_COUNTRY)),
                                            FEED_ACCEPT), build_warnings)
    return out


class Source:
    def __init__(self, name, fetch, build, interval):
        self.name, self.fetch, self.build = name, fetch, build
        self.interval = max(60, int(interval))
        self.snapshot, self.lines, self.meta = "", [], {}
        self.data = None  # the last good answer, for /api/weather
        self.ok, self.success_at, self.next_at, self.errors, self.duration = False, None, 0.0, 0, 0.0
        self.asked_at = None  # the first poll
        self.active_at = None  # somebody uses it
        self.failures, self.failing_since = 0, None  # in a row

    def fresh(self, now, pace=0):
        """Three intervals; when it is asked less often (`pace`), as much longer."""
        return self.success_at is not None and now - self.success_at < max(self.interval, pace) + 2 * self.interval


class Poller:
    def __init__(self, source_map=None, clock=time.time, place=HOME, idle=None):
        self.place = place
        self.idle = IDLE_SECONDS if idle is None else idle
        source_map = sources() if source_map is None else source_map
        self.sources = [Source(n, f, b, INTERVALS.get(n, 900)) for n, (f, b) in source_map.items()]
        self.clock = clock
        self.lock = threading.Lock()
        self.temperatures = {}  # model time -> temperature, the last hour
        self.api_cache, self.api_lock = {}, threading.Lock()
        self.refresh_lock = threading.Lock()

    def touch(self, only=None):
        """The place (or one source of it) is in use: poll it at the normal pace for ACTIVE_SECONDS."""
        for s in self.sources:
            if only is None or s.name == only:
                s.active_at = self.clock()

    def active(self, src):
        return not self.idle or (src.active_at is not None and self.clock() - src.active_at < ACTIVE_SECONDS)

    def in_use(self):
        return any(self.active(s) for s in self.sources if s.name != "warnings")  # these serve the other places as well

    def pace(self, src, user):
        """Seconds between two polls of the source for this reader."""
        if not self.active(src):
            return max(self.idle, src.interval)
        return max(src.interval, CHECK_SECONDS) if self.idle and not user and src.name in MODELS else src.interval

    def due(self, src, user):
        now = self.clock()
        return now >= src.next_at and (src.success_at is None or now - src.success_at >= self.pace(src, user))

    def poll(self, src):
        now = self.clock()
        started = time.monotonic()
        src.asked_at = now if src.asked_at is None else src.asked_at
        try:
            m = Metrics({"location": LOCATION_NAME})
            HOSTS.reader.idle = not self.active(src)
            data = src.fetch()
            src.build(m, data)
            with self.lock:
                src.lines, src.meta, src.data = m.lines, m.meta, data
                if src.name == "forecast":
                    self.remember_temperature(data)
                src.ok, src.success_at, src.next_at = True, now, now + src.interval + spread(src.interval)
                src.failures, src.failing_since = 0, None
        except Exception as e:  # network, HTTP or format errors: keep the last good data for a while
            with self.lock:
                # a refusal ("too many requests") is respected longer than a broken connection
                longest = max(src.interval, 3600) if getattr(e, "code", None) in (401, 403, 429) else src.interval
                src.ok, src.next_at = False, now + min(longest, RETRY_SECONDS * 2 ** min(src.failures, 10))
                src.errors, src.failures = src.errors + 1, src.failures + 1
                src.failing_since = now if src.failing_since is None else src.failing_since
            log(f"{src.name} failed: {type(e).__name__}: {e}")
        finally:
            src.duration = time.monotonic() - started

    def remember_temperature(self, data):
        cur = data.get("current") or {}
        at, temp = local_ts(cur.get("time"), data.get("utc_offset_seconds")), number(cur.get("temperature_2m"))
        if at is not None and temp is not None:
            self.temperatures[at] = temp
            self.temperatures = {t: v for t, v in self.temperatures.items() if at - 3600 <= t <= at}

    def poll_due(self):
        for src in self.sources:
            if self.due(src, True):
                self.poll(src)

    def refresh(self, wait=6.0, user=True, only=None):
        # Simultaneous readers of a new place wait for the first one instead of finding it empty
        with self.refresh_lock:
            self.refresh_due(wait, user, only)

    def refresh_due(self, wait, user, only):
        """On-demand poll: due sources in parallel. The forecast is waited for; the others get `wait`
        seconds, a slower answer is there for the next request."""
        started, threads = time.monotonic(), []
        with self.lock:
            due = [s for s in self.sources if self.due(s, user) and only in (None, s.name)]
            for s in due:
                s.next_at = self.clock() + RETRY_SECONDS  # nobody else starts it meanwhile
        for s in due:
            threads.append((s, threading.Thread(target=self.poll, args=(s,), daemon=True)))
            threads[-1][1].start()
        for s, th in threads:
            limit = REQUEST_TIMEOUT if s.name == "forecast" and s.data is None else wait
            th.join(max(0.0, limit - (time.monotonic() - started)))

    def run(self):
        while True:
            self.refresh()
            time.sleep(5)

    def healthy(self):
        now = self.clock()
        return any(s.name == "forecast" and s.fresh(now, self.pace(s, True)) for s in self.sources)

    def api(self, user=True):
        """The JSON document of /api/weather, or None while there is no fresh forecast."""
        with self.api_lock:
            now = self.clock()
            built_at, body = self.api_cache.get(user, (0.0, None))
            if body is None or not 0 <= now - built_at < API_CACHE_SECONDS:
                body = self.build_api(now, user)
                self.api_cache[user] = (now, body)
            return body

    def fresh(self, name, user=True):
        """Data of one source, or None when it is off or out of date."""
        now = self.clock()
        with self.lock:
            return next((s.data for s in self.sources if s.name == name and s.fresh(now, self.pace(s, user))), None)

    def build_api(self, now, user=True):
        with self.lock:
            snapshot = [(s.name, s.data if s.fresh(now, self.pace(s, user)) else None, s.ok or not s.errors, s.success_at) for s in self.sources]  # not asked yet is not broken
            temperatures = dict(self.temperatures)
            # A forecast kept longer than usual (nobody uses the place) is dated by itself: the reader says how old it is
            dated = next((s.success_at for s in self.sources if s.name == "forecast" and s.success_at and not s.fresh(now)), now)
        # a source without fresh data stays null: "no data" must not look like "no warnings"
        out = {"api": 1, "generated_at": round(dated),
               "location": {**{k: self.place[k] for k in ("id", "name", "latitude", "longitude")}, "timezone": self.place["timezone"]},
               "utc_offset_seconds": next((d.get("utc_offset_seconds") or 0 for name, d, _, _ in snapshot if name == "forecast" and d), 0),
               "current": None, "hourly": [], "daily": [], "station": None, "air": None, "air_global": None, "air_silam": None, "air_station": None, "official": None, "warnings": None,
               "minutes": [], "sea": None, "spread": None, "ensemble": None, "own": None, "rain_check": None, "snow_check": None, "snow_before": None, "thaw_before": None, "flat": None,
               "sources": {name: {"ok": ok, "updated": None if at is None else round(at)} for name, _, ok, at in snapshot}}
        offset = out["utc_offset_seconds"]
        for name, data, _, _ in snapshot:
            if data is not None:
                try:
                    out.update(json_part(name, data, now, offset))
                except Exception as e:  # one odd source must not take the others down
                    log(f"{name}: no JSON: {type(e).__name__}: {e}")
        if country_of(self.place["id"]):
            out["flat"] = None  # checked in Cyprus only, elsewhere the houses are heated
        parts = {name: data for name, data, _, _ in snapshot if data is not None}
        if "lessons" in parts and "models" in parts:
            try:
                out.update(own_forecast(parts["lessons"], parts["models"], out["daily"], out["hourly"], offset))
            except Exception as e:
                log(f"own forecast: {type(e).__name__}: {e}")
            try:
                out.update(fresh_basis(parts["lessons"], parts["models"], (parts.get("forecast") or {}).get("past_hourly"), out, offset))
            except Exception as e:
                log(f"next hours: {type(e).__name__}: {e}")
        rain_chances((parts.get("lessons") or {}).get("chances") or {}, out["hourly"], out["daily"], (parts.get("models") or {}).get("daily"), offset)
        cur = out["current"]
        if not cur or cur["temperature"] is None:
            return None
        before = temperatures.get((cur["time"] or 0) - 900)
        cur["temperature_change_15m"] = None if before is None else round(cur["temperature"] - before, 1)
        return json.dumps(out, ensure_ascii=False, separators=(",", ":"))

    def metrics(self):
        now = self.clock()
        status = Metrics({"location": LOCATION_NAME})
        merged = Metrics()
        with self.lock:
            status.add("weather_up", 1 if self.healthy() else 0, None,
                       "1 while the forecast (Open-Meteo) was read successfully within three intervals.")
            status.add("weather_place_active", 1 if self.in_use() else 0, None,
                       "0 while nobody uses the main place: it is polled once in IDLE_SECONDS and its values are absent in between.")
            for s in self.sources:
                lab = {"source": s.name}
                status.add("weather_source_up", 1 if s.ok else 0, lab, "1 if the last poll of the source succeeded.")
                status.add("weather_source_last_success_timestamp_seconds",
                           None if s.success_at is None else round(s.success_at), lab, "Time of the last successful poll.")
                status.add("weather_source_errors_total", s.errors, lab, "Failed polls since start.", "counter")
                status.add("weather_source_poll_duration_seconds", round(s.duration, 3), lab, "Duration of the last poll.")
                status.add("weather_source_interval_seconds", s.interval, lab, "Configured poll interval.")
                if s.fresh(now):
                    merged.lines += s.lines
                    for k, v in s.meta.items():
                        merged.meta.setdefault(k, v)
        return status.render() + merged.render(), self.healthy()


# --- Automatic stations of the Department of Meteorology of Cyprus -----------------------------
GAUGE_SECONDS = 600  # the file is renewed every ten minutes
GAUGE_LONGEST = 6 * 3600  # after failures it is asked less and less often, a refusal at once this seldom
GAUGE_KEEP = 3 * 3600  # seconds of readings held for the reader who stores them
GAUGE_FRESH = 2700  # an older reading says nothing about now
GAUGE_ODD = 10  # degrees from the model: a broken thermometer
GAUGE_NAMES = {"Air Temperature (1.2m)": "temperature", "Relative Humidity (1.2m)": "humidity", "Accumulated Rainfall (10 min.)": "rain",
               "Wind Speed (10m)": "wind_speed", "Wind Direction (10m)": "wind_direction", "Atmospheric Pressure (QNH)": "pressure",
               "Atmospheric Pressure (Mean Sea Level)": "pressure", "Snow Depth": "snow_depth"}
GAUGE_LIMITS = {"temperature": (-25, 55), "humidity": (0, 100), "rain": (0, 100), "wind_speed": (0, 80), "wind_direction": (0, 360), "pressure": (900, 1080), "snow_depth": (0, 600)}


def read_gauges(text, now):
    """[{station, time, temperature, humidity, rain, wind_speed, wind_direction, pressure, snow_depth}]: rain - mm in ten minutes, wind - m/s, snow - cm."""
    out = []
    for part in ET.fromstring(text).iter("observations"):
        at = re.match(r"(\d{4})-(\d\d)-(\d\d) (\d\d:\d\d)", part.findtext("date_time") or "")
        station = (part.findtext("station_code") or "").strip()
        if not at or not re.fullmatch(r"[A-Z0-9_]{2,30}", station):
            continue
        row = {"station": station, "time": int(cyprus_time(f"{at[3]}/{at[2]}/{at[1]} {at[4]}")), **dict.fromkeys(GAUGE_LIMITS)}
        for x in part.iter("observation"):
            name = GAUGE_NAMES.get((x.findtext("observation_name") or "").split(" at ")[0].strip())
            value = number(x.findtext("observation_value"))
            if not name or value is None:
                continue
            if name == "wind_speed" and "knot" in (x.findtext("observation_unit") or "").lower():
                value = round(value * KNOT, 1)
            low, high = GAUGE_LIMITS[name]
            row[name] = value if low <= value <= high else None
        if row["time"] <= now + 600 and any(row[k] is not None for k in GAUGE_LIMITS):
            out.append(row)
    if not out:
        raise ValueError("no readings in the file of the stations")
    return out


class Gauges:
    """All stations are one small file. It is asked once in ten minutes, and sent again only when it has changed."""

    def __init__(self, clock=time.time, fetch=None):
        self.clock, self.lock = clock, threading.Lock()
        self.fetch = fetch or (lambda: http_get(GAUGES_URL, "application/xml, text/xml"))
        self.readings = {}  # (station, time) -> reading
        self.failures, self.failing_since = 0, None

    def step(self):
        """One request; returns how long to wait before the next one."""
        now = self.clock()
        try:
            found = read_gauges(self.fetch(), now)
            with self.lock:
                self.readings.update({(r["station"], r["time"]): r for r in found})
                self.readings = {k: r for k, r in self.readings.items() if now - r["time"] <= GAUGE_KEEP}
            self.failures, self.failing_since = 0, None
            return GAUGE_SECONDS
        except Exception as e:  # noqa: BLE001 - network, HTTP or format errors
            self.failures += 1
            self.failing_since = self.failing_since or now
            log(f"gauges failed: {type(e).__name__}: {e}")
            return GAUGE_LONGEST if getattr(e, "code", None) in (401, 403, 429) else min(GAUGE_LONGEST, GAUGE_SECONDS * 2 ** min(self.failures, 10))

    def run(self):
        while True:
            pause = self.step()
            time.sleep(pause + spread(pause))

    def document(self):
        with self.lock:
            return {"readings": sorted(self.readings.values(), key=lambda r: (r["time"], r["station"]))}

    def now_at(self, station, model):
        """The fresh reading of the station of a town, or None. model - the temperature the forecast gives for now."""
        with self.lock:
            last = max((r for r in self.readings.values() if r["station"] == station), key=lambda r: r["time"], default=None)
        if not last or last["temperature"] is None or not -600 <= self.clock() - last["time"] <= GAUGE_FRESH or abs(last["temperature"] - model) > GAUGE_ODD:
            return None
        return {"service": "cydom", **last}


def country_of(place_id):
    """The prefix of two letters: ru-moscow -> ru; without one it is Cyprus."""
    head, dash, _ = place_id.partition("-")
    return head if dash and len(head) == 2 else ""


class Places:
    """The JSON documents of all places. The main one is polled on schedule, the others on demand."""

    def __init__(self, main, configured=None, make=None, make_north=None, fetch_past=fetch_history, stations=None, gauges=None):
        self.main, self.pollers, self.gauges = main, {}, gauges
        self.fetch_past, self.past = fetch_past, {}
        make = make or self.make
        make_north = make_north or (lambda clock: Poller(
            {"kktc_warnings": (lambda: translated(read_kktc_warnings(KKTC_STATIONS.get()), "tr"), no_metrics)}, clock))
        for raw in PLACES if configured is None else configured:
            place = place_info(raw)
            if (place["latitude"], place["longitude"]) == (main.place["latitude"], main.place["longitude"]):
                main.place = dict(main.place, id=place["id"], name=place["name"], region=place["region"],
                                  air_station=place["air_station"] or main.place["air_station"], gauge=place["gauge"])
                self.pollers[place["id"]] = main
            else:
                self.pollers[place["id"]] = make(place)
        # Northern warnings are about the whole island too: every place gets them, the reader picks the services
        self.north = make_north(main.clock) if any(p.place.get("kktc_station") for p in self.pollers.values()) else None
        self.stations = STATIONS if stations is None else stations
        # By country: nobody asks for the stations of a country without users
        self.instruments = {c: Poller(station_sources([s for s in self.stations if s.get("country", "") == c], main.clock), main.clock, idle=main.idle)
                            for c in dict.fromkeys(s.get("country", "") for s in self.stations)}
        self.listing = [{**{k: p.place[k] for k in ("id", "name", "region", "timezone", "air_station", "sea")},
                         "air_models": ["europe", "silam", "global"] if in_europe(p.place) else ["silam", "global"]}
                        for p in self.pollers.values()]
        self.past_locks = {id(p): threading.Lock() for p in [main, *self.pollers.values()]}

    def make(self, place):
        poller = Poller(sources(place, warnings=False), self.main.clock, place)
        for s in poller.sources:
            if s.name == "forecast":
                s.interval = max(s.interval, PLACE_FORECAST_SECONDS)
        return poller

    def silence(self):
        """How long every source of every place has been failing; the places nobody uses are not here."""
        now, m = self.main.clock(), Metrics()
        shared = [("", "", self.north), *(("", c, x) for c, x in self.instruments.items())]
        for place, country, poller in [(p, country_of(p), x) for p, x in self.pollers.items()] + [x for x in shared if x[2]]:
            with poller.lock:
                for s in poller.sources:
                    if s.asked_at is not None and poller.active(s):
                        m.add("weather_place_source_silent_seconds", 0 if s.failing_since is None else max(0, round(now - s.failing_since)), {"country": country or "cy", "place": place, "source": s.name},
                              "Seconds since the source began to fail for the place; 0 while it answers.")
        if self.gauges:
            since = self.gauges.failing_since
            m.add("weather_place_source_silent_seconds", 0 if since is None else max(0, round(now - since)), {"country": "cy", "place": "", "source": "gauges"})
        return m.render()

    def known(self, place_id):
        return not place_id or place_id in self.pollers

    def document(self, place_id="", reader=""):
        """reader: "user" - a person, the place is in use and gets fresh data; "check" - the place is in use, the models may
        be hours old; "" - whoever looks at what there is. The difference exists only with IDLE_SECONDS."""
        poller, user = self.pollers.get(place_id, self.main), reader == "user" or not self.main.idle
        cyprus = not any(poller.place.get(k) for k in ("roshydromet_area", "ims_areas")) and poller.place.get("warnings", True)
        own = self.instruments.get(country_of(poller.place["id"]))
        if reader:
            poller.touch()
            for shared in (own, self.north if cyprus else None):
                if shared:
                    shared.touch()
            if cyprus:
                self.main.touch("warnings")
        if poller is not self.main or self.main.idle:
            poller.refresh(user=user)
        if cyprus and self.main.idle and poller is not self.main:
            self.main.refresh(3, user, "warnings")
        body = poller.api(user)
        if body is None or not self.listing:
            return body
        doc = json.loads(body)
        doc["places"] = self.listing
        doc["stations"] = self.around(poller.place, own, user)
        doc["town"] = self.gauges.now_at(poller.place["gauge"], doc["current"]["temperature"]) if self.gauges and poller.place.get("gauge") else None
        fresh = doc.pop("fresh", None)
        soon = fresh_hours(fresh, doc["stations"]) if fresh else []
        if soon and (doc["own"] or {}).get("hours"):
            by = {h["time"]: h["temperature"] for h in soon}
            doc["own"]["hours"] = [dict(h, temperature=by.get(h["time"], h["temperature"])) for h in doc["own"]["hours"]]
        elif soon:  # no forecast of ours by the hour here: only the next hours are corrected
            doc["near"] = {"station": fresh["station"], "hours": [h for h in soon if h["time"] >= doc["hourly"][0]["time"]]}
        service = "roshydromet" if poller.place.get("roshydromet_area") else "ims" if poller.place.get("ims_areas") else ""
        if service:  # the Cypriot services do not concern it
            own, now = poller.fresh(service, user), self.main.clock()
            doc["warning_sources"] = {service: own is not None}
            doc["warnings"] = None if own is None else [w for w in own if w["expires"] is None or w["expires"] > now]
            if doc["official"]:
                doc["official"]["service"] = service
            return json.dumps(doc, ensure_ascii=False, separators=(",", ":"))
        if not poller.place.get("warnings", True):  # no service of this country publishes them for programs
            doc["warning_sources"], doc["warnings"] = {}, None
            if doc["official"] and country_of(poller.place["id"]) == "am":
                doc["official"]["service"] = "armenia"
            return json.dumps(doc, ensure_ascii=False, separators=(",", ":"))
        feed = self.main.fresh("warnings", user)
        known = {"meteoalarm": None if feed is None else read_warnings(feed, self.main.clock())}
        if self.north:
            self.north.refresh(3, user)
            known["kktc"] = self.north.fresh("kktc_warnings", user)
        doc["warning_sources"] = {service: found is not None for service, found in known.items()}
        found = [w for w in known.values() if w is not None]
        doc["warnings"] = sum(found, []) if found else None
        return json.dumps(doc, ensure_ascii=False, separators=(",", ":"))

    def around(self, place, instruments, user):
        """The latest temperature of every station of the country; `near` marks those within reach of the place."""
        if not instruments:
            return []
        instruments.refresh(3, user)
        found = {**(instruments.fresh("stations_metar", user) or {}), **(instruments.fresh("stations_synop", user) or {})}
        return [{**{k: found[s["id"]][k] for k in ("service", "id", "time", "temperature")}, **{k: s[k] for k in ("name", "latitude", "longitude")},
                 **{k: found[s["id"]][k] for k in ("weather", "wind_speed", "wind_gust", "visibility") if found[s["id"]].get(k) is not None},
                 "near": kilometres(place, s) < STATION_RADIUS}
                for s in self.stations if s["id"] in found and s.get("country", "") == country_of(place["id"])]

    def days_seen(self, place_id):
        """{station, days: {date: [lowest, highest, rain or snow, snow]}} of the airport nearby; None = no airport or not read yet."""
        poller = self.pollers.get(place_id, self.main)
        with poller.lock:
            found = next((s.data for s in poller.sources if s.name == "lessons"), None)
        return {"station": found["station"], "days": found["seen"]} if found and found["seen"] is not None else None

    def history(self, place_id=""):
        """The last days of a place by the hour, or None when the source does not answer."""
        poller = self.pollers.get(place_id, self.main)
        with self.past_locks[id(poller)]:
            now = self.main.clock()
            when, body = self.past.get(id(poller), (None, None))
            if when is None or not 0 <= now - when < HISTORY_CACHE_SECONDS:
                try:
                    hours = json_history(*self.fetch_past(poller.place), now)
                except Exception as e:  # noqa: BLE001 - the reader keeps what it has
                    log(f"history of {place_id or 'the main place'}: {e}")
                    return None
                body = json.dumps({"generated_at": round(now), "hours": hours}, separators=(",", ":")) if hours else None
                if body:
                    self.past[id(poller)] = (now, body)
            return body


def make_handler(poller, places=None, radar=None):
    places = places or Places(poller, [])

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.startswith("/metrics"):
                self._send(200, poller.metrics()[0] + places.silence() + (radar.metrics() if radar else "") + HOSTS.metrics(), "text/plain; version=0.0.4; charset=utf-8")
            elif self.path.split("?")[0] in ("/api/weather", "/api/history"):
                query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                place_id = (query.get("place") or [""])[0]
                if not places.known(place_id):
                    self._send(404, '{"error":"unknown place"}', "application/json; charset=utf-8")
                    return
                past = self.path.startswith("/api/history")
                body = places.history(place_id) if past else places.document(place_id, (query.get("for") or [""])[0])
                self._send(503 if body is None else 200, body or '{"error":"no %s"}' % ("history" if past else "fresh forecast"),
                           "application/json; charset=utf-8")
            elif self.path.split("?")[0] == "/api/archive":
                query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                body = archive_answer(places, *((query.get(k) or [""])[0] for k in ("place", "year", "station")))
                self._send(404 if body is None else 200, json.dumps(body or {"error": "not in the archive"}, ensure_ascii=False, separators=(",", ":")),
                           "application/json; charset=utf-8")
            elif self.path.split("?")[0] == "/api/days":
                place_id = (urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get("place") or [""])[0]
                body = places.days_seen(place_id) if places.known(place_id) else None
                self._send(404 if body is None else 200, json.dumps(body or {"error": "no airport here"}, separators=(",", ":")),
                           "application/json; charset=utf-8")
            elif self.path.split("?")[0] == "/api/radar":
                place_id = (urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get("place") or [""])[0]
                body = None if radar is None else radar.place(place_id) if place_id else radar.document()
                self._send(404 if body is None else 200, json.dumps(body or {"error": "no radar here"}, separators=(",", ":")),
                           "application/json; charset=utf-8")
            elif self.path.split("?")[0] == "/api/gauges":
                body = places.gauges.document() if places.gauges else {"error": "the stations are not collected"}
                self._send(200 if places.gauges else 404, json.dumps(body, separators=(",", ":")), "application/json; charset=utf-8")
            elif self.path.startswith("/health"):
                ok = poller.healthy()
                self._send(200 if ok else 503, "ok\n" if ok else "forecast not read recently\n", "text/plain")
            else:
                self._send(404, "see /metrics and /api/weather\n", "text/plain")

        def _send(self, code, body, ctype):
            data = body.encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    return Handler


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        if not isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError)):  # the reader hung up, as health checks do
            super().handle_error(request, client_address)


def archive_answer(places, place, year, station):
    """What is kept: the years of the places, one year of a place or everything of an airport. None = there is no such thing."""
    if not DATA_DIR:
        return None
    if station:
        return read_kept(f"stations/{station}.json.gz") if station in {str(s["id"]) for s in places.stations} else None
    if place:
        return read_kept(Years.name(place, int(year))) if place in places.pollers and year.isdecimal() else None
    return {"years": {p: Years([]).years(p) for p in places.pollers}}


def main():
    poller = Poller()
    log(f"weather exporter {__version__}: {LOCATION_NAME} ({LATITUDE}, {LONGITUDE}), sources "
        + ", ".join(f"{s.name} every {s.interval}s" for s in poller.sources)
        + f", listening on {LISTEN_ADDRESS}:{PORT}")
    threading.Thread(target=poller.run, daemon=True).start()
    gauges = Gauges() if GAUGES else None
    if gauges:
        threading.Thread(target=gauges.run, daemon=True).start()
    places = Places(poller, gauges=gauges)
    if DATA_DIR and ARCHIVE_PLACES:
        threading.Thread(target=Years([p.place for k, p in places.pollers.items() if k in ARCHIVE_PLACES]).run, daemon=True).start()
    radar = None
    if DATA_DIR and RADAR:
        radar = Radar([p.place for k, p in places.pollers.items() if country_of(k) == ""] + [x for x in STATIONS if x.get("country", "") == "" and not str(x["id"]).isdigit()])
        threading.Thread(target=radar.run, daemon=True).start()
    Server((LISTEN_ADDRESS, PORT), make_handler(poller, places, radar)).serve_forever()


if __name__ == "__main__":
    main()
