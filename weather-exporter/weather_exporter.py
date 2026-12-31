#!/usr/bin/env python3
"""Prometheus exporter for the weather at one place (Paphos, Cyprus by default), read-only.

Free sources without API keys, each polled on its own schedule:
  forecast     Open-Meteo forecast API: current conditions (15-minute model data), the next
               FORECAST_HOURS hours and FORECAST_DAYS days, sunrise and sunset;
  air_quality  Open-Meteo air quality API: European AQI, PM10, PM2.5, dust, ozone, NO2;
  metar        the METAR of a nearby airport (aviationweather.gov): what the instruments measure;
  models       the next days by three models: how far they disagree, and what our own forecast is made of;
  lessons      once a day: what the models promised against the reports of the airport nearby, kept for weather_engine.py;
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
import json
import sys
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from weather_common import (
    ACTIVE_SECONDS, AIR_DAILY, AIR_QUALITY, AIR_QUALITY_URL, API_CACHE_SECONDS, ARCHIVE_PLACES, ARMENIA_AIR_URL, CHECK_SECONDS, DATA_DIR, FEED_ACCEPT,
    FORECAST_URL, GAUGES, GAUGES_URL, HISTORY_CACHE_SECONDS, HISTORY_DAYS, HOME, HOSTS, IDLE_SECONDS, INTERVALS, LATITUDE, LISTEN_ADDRESS,
    LOCATION_NAME, LONGITUDE, MARINE_URL, METAR_URL, METEOALARM_COUNTRY, METEOALARM_URL, MODELS, Metrics, PLACES, PLACE_FORECAST_SECONDS, PORT, RADAR,
    REQUEST_TIMEOUT, RETRY_SECONDS, STATIONS, STATION_RADIUS, TAUGHT, WMO_URL, __version__, country_of, http_get, kilometres, local_ts, log,
    no_metrics, number, place_info, read_kept, spread)
from weather_services import (
    AIR_STATION_MAX_AGE, GAUGE_FRESH, GAUGE_KEEP, GAUGE_LONGEST, GAUGE_ODD, GAUGE_SECONDS, IMS_WARNINGS, KKTC_FORECAST, KKTC_STATIONS,
    RoshydrometArea, build_metar, build_official, build_warnings, georgia_air_url, ims_forecast, ims_warnings, in_europe, json_metar, json_official,
    json_silam, read_armenia_air, read_gauges, read_georgia_air, read_kktc_forecast, read_kktc_station, read_kktc_warnings, read_silam, read_warnings,
    silam_url, station_reading, station_sources, translated)
from weather_forecast import (
    POLLEN, RAIN_RADIUS, Years, build_air_quality, build_forecast, collect_past, engine_metrics, ensemble_url, forecast_url, fresh_basis, fresh_hours,
    hours_by_start, json_air_quality, json_forecast, json_marine, json_models, json_rows, models_url, nearest, own_forecast, rain_chances, sky_hours,
    read_ensemble, read_forecast, thermometers)
from weather_radar import Radar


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
    if DATA_DIR and (stations or airport):
        out["lessons"] = (lambda: collect_past(place, stations, airport), no_metrics)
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
        learnt = TAUGHT.lessons(self.place["id"])
        if "models" in parts:
            sky = sky_hours(parts.get("forecast"), offset)
            try:
                out.update(own_forecast(learnt, parts["models"], out["daily"], out["hourly"], offset, sky))
            except Exception as e:
                log(f"own forecast: {type(e).__name__}: {e}")
            try:
                out.update(fresh_basis(learnt, parts["models"], (parts.get("forecast") or {}).get("past_hourly"), out, offset, sky))
            except Exception as e:
                log(f"next hours: {type(e).__name__}: {e}")
        rain_chances(learnt["chances"], out["hourly"], out["daily"], (parts.get("models") or {}).get("daily"), offset)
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
        found = TAUGHT.lessons(self.pollers.get(place_id, self.main).place["id"])
        return {"station": found["station"], "days": found["seen"]} if found["seen"] is not None else None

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
                self._send(200, poller.metrics()[0] + places.silence() + (radar.metrics() if radar else "") + engine_metrics() + HOSTS.metrics(), "text/plain; version=0.0.4; charset=utf-8")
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
            elif self.path.split("?")[0] == "/api/engine":
                body = TAUGHT.get("report")
                self._send(404 if body is None else 200, json.dumps(body or {"error": "nothing is learnt yet"}, separators=(",", ":")), "application/json; charset=utf-8")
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
