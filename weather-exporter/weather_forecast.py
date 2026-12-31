"""Forecasts of the models: Open-Meteo, the ensembles, the past kept for learning, and our own forecast with what weather_engine.py has learnt."""
import csv
import io
import json
import math
import os
import threading
import time
import urllib.parse

from weather_common import (
    AIR_DAILY, AMOUNT_TRACE, ARCHIVE_YEARS, DATA_DIR, DAY, DUST_HIGH, ENSEMBLE_URL, FORECAST_DAYS, FORECAST_HOURS, FORECAST_URL, H, HOME, HOSTS, Metrics,
    PAST_FORECASTS_URL, PAST_METAR_URL, QUOTA_ARCHIVE, STATIONS, SYNOP_URL, TAUGHT, Values, average, column, country_of, http_get, keep, kilometres,
    local_date_of, local_ts, log, logistic, mean_amount, number, read_kept, scaled, waves)
from weather_school import SKY, net_chance, taught, with_school
from weather_services import synop_reports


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
POLLEN = ("alder", "birch", "grass", "mugwort", "olive", "ragweed")  # grains per cubic metre, Europe only


def daily_max(hourly, field):
    """Highest hourly value of every local date."""
    out = {}
    for when, value in zip(hourly.get("time") or [], hourly.get(field) or []):
        value = number(value)
        if value is not None:
            out[when[:10]] = max(value, out.get(when[:10], value))
    return out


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


def forecast_url(place=HOME):
    return FORECAST_URL + "?" + urllib.parse.urlencode({
        "latitude": place["latitude"], "longitude": place["longitude"], "timezone": place["timezone"], "wind_speed_unit": "ms",
        "forecast_days": FORECAST_DAYS, "forecast_hours": FORECAST_HOURS + 1, "past_hours": PAST_HOURS,
        "current": "temperature_2m,relative_humidity_2m,apparent_temperature,dew_point_2m,precipitation,weather_code,"
                   "cloud_cover,pressure_msl,wind_speed_10m,wind_direction_10m,wind_gusts_10m,uv_index,is_day",
        "hourly": ",".join((*HOURLY, *(() if country_of(place["id"]) else (k for k in SKY if k not in HOURLY)))),  # the network looks at the sky in Cyprus only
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
LEARN_DAYS = 120  # rain is rare: it needs a long period
ARCHIVE_URL = "https://archive-api.open-meteo.com/v1/archive"
ARCHIVE_HOURLY = ("temperature_2m", "relative_humidity_2m", "precipitation", "weather_code", "cloud_cover", "wind_speed_10m", "wind_gusts_10m")
LEARN_RADIUS = 20  # km from the place to the thermometer
RAIN_RADIUS = 30  # km to the airport whose reports of rain are counted: the habits of a model are alike farther than the temperature
WET = 1  # mm a day: the model promises rain
FRESH_HOURS = 6  # what the thermometer has just shown says something about so many hours ahead
FRESH_ODD = 10  # degrees: such a difference is a broken reading
RAIN_CASES = 10  # days with the same promise
SNOWY = 1  # cm a day: the model promises snow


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
    """With the sky where the network looks at it."""
    sky = [f"{k}_previous_day1" for k in SKY] if looks_at_sky(station) else []
    return PAST_FORECASTS_URL + "?" + urllib.parse.urlencode({
        "latitude": station["latitude"], "longitude": station["longitude"], "timezone": zone, "past_days": days, "forecast_days": 1,
        "hourly": ",".join(["precipitation_probability", *sky])})


def looks_at_sky(station):
    return "at" in (taught("temperature", station["id"]) or {})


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


class Past:
    """What was promised for the airports and what they saw. The sources are asked for the whole period once, then for the last days;
    everything is kept in DATA_DIR and never thrown away. The archives of reports get one request at a time."""

    def __init__(self, clock=time.time, pause=5):
        self.clock, self.pause, self.lock = clock, pause, threading.Lock()

    def collect(self, station, zone):
        """The newest days are added to stations/<id>.json.gz."""
        name = f"stations/{station['id']}.json.gz"
        with self.lock:
            now = self.clock()
            known = read_kept(name) or {"metar": {}, "forecast": {}}
            recent = min(max(known[k], default="") for k in known) >= time.strftime("%Y-%m-%d", time.gmtime(now - 5 * DAY))
            last = known["forecast"][max(known["forecast"])] if recent else {}
            whole = "probability" in last and all(f"temperature_2m_previous_day1_{m}" in last for m in EXTRA) and (
                "cloud_cover_previous_day1" in last or not looks_at_sky(station))  # older versions kept less
            days = 7 if whole else LEARN_DAYS
            try:
                metar = (past_synop(station, now, days) if str(station["id"]).isdigit() else
                         read_past_metar(http_get(past_metar_url(station, now, days), "text/csv, text/plain", 60)))
                time.sleep(self.pause)
                hourly = json.loads(http_get(past_forecasts_url(station, zone, days), timeout=60)).get("hourly") or {}
                chance = json.loads(http_get(past_chances_url(station, zone, days), timeout=60)).get("hourly") or {}
                for k in [k for k in chance if k != "time"]:
                    said = dict(zip(chance.get("time") or [], chance[k]))
                    hourly["probability" if k == "precipitation_probability" else k] = [said.get(t) for t in hourly.get("time") or []]
            except OSError as e:
                if not recent:
                    raise
                log(f"past days of {station['id']}: {type(e).__name__}: {e}, the kept ones are used")
            else:
                names = [k for k in hourly if k != "time"]
                fresh = {t: {k: hourly[k][i] for k in names} for i, t in enumerate(hourly.get("time") or [])}
                known = {"metar": {**known["metar"], **metar}, "forecast": {**known["forecast"], **fresh}}
                keep(name, known)


PAST = Past()


def engine_metrics():
    """How long ago the engine has learnt, and how wrong it and the others were; nothing before its first night."""
    report, m = TAUGHT.get("report"), Metrics()
    if report:
        m.add("weather_engine_last_night_timestamp_seconds", report["at"], None, "When weather_engine.py last learnt.")
        for p in report["places"]:
            for by in ("open_meteo", "ours", "engine"):
                m.add("weather_forecast_error_degrees", p[by], {"place": p["place"], "by": by}, "Mean mistake of the temperature by the hour a day ahead, the last five weeks, checked on days not known before.")
    return m.render()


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


def archive_url(place, year):
    return ARCHIVE_URL + "?" + urllib.parse.urlencode({
        "latitude": place["latitude"], "longitude": place["longitude"], "timezone": place["timezone"], "wind_speed_unit": "ms",
        "start_date": f"{year}-01-01", "end_date": f"{year}-12-31", "hourly": ",".join(ARCHIVE_HOURLY)})


# --- The next hours: a forecast that is wrong now is wrong the same way for a while -----------------------------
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
def chance_by_amount(curve, mm):
    """%, None without a curve or an amount."""
    return None if not curve or mm is None else round(100 * logistic(curve[0] + curve[1] * math.log(mm + AMOUNT_TRACE)))


def chance_of(table, chance):
    """The counted chance, %, between the steps along a straight line."""
    return None if chance is None or not table else round(along(table, chance))


def rain_chances(tables, hourly, daily, models=None, offset=0):
    """Puts the counted chances beside those of the model: `chance` of the hour, `chance_half` when it is the wettest hour of several, `chance` of the day.
    models: the days of the other models, for the curve of amounts."""
    models = models or {}
    rows_ = {date: i for i, date in enumerate(models.get("time") or [])}
    for h in hourly:
        h["chance"], h["chance_half"] = (chance_of(tables.get(k), h["precipitation_probability"]) for k in ("hour", "half"))
    for d in daily[:CHANCE_DAYS]:
        i = rows_.get(d.get("date"))
        amounts = [d.get("precipitation"), *(None if i is None else column(models, f"precipitation_sum_{m}", i) for m in (*COMPARED, *EXTRA))]
        by_amount = chance_by_amount(tables.get("amount"), mean_amount(amounts))
        d["chance"] = chance_of(tables.get("day"), d["precipitation_probability"])
        by_net = net_chance(tables.get("net"), amounts, d.get("date"))
        if by_net is not None:
            d["chance_net"] = round(by_net)  # what the network itself says; people ask it in the chat
            others = [x for x in (by_amount, d["chance"], d["precipitation_probability"]) if x is not None]
            by_amount = round((by_net + others[0]) / 2) if others else round(by_net)
        if by_amount is not None:  # a day is not drier than its wettest hour, counted from another forecast
            d["chance"] = max(by_amount, *(h["chance"] or 0 for h in hourly if h.get("time") and local_date_of(h["time"], offset) == d["date"]), 0)


CHANCE_DAYS = 4  # a promise for a later day comes true less often than the counted ones


ENGINE_MOST = 3  # degrees: a larger correction is a mistake of the engine itself


def engine_correction(engine, each, ours, hour, date, sky=None):
    """What weather_engine.py adds to our forecast of an hour. each: the models without their usual mistakes, None = it says nothing. The features are those of Pupil.features."""
    middle = average([t for t in each if t is not None])
    each = [middle if t is None else t for t in each]
    features = [*(t - ours for t in each), math.sqrt(average([(t - middle) ** 2 for t in each])), 0.0 if engine["level"] is None else ours - engine["level"]]
    found = engine["base"][hour] + sum(w * f for w, f in zip(engine["weights"], features))
    if engine.get("school"):
        found = with_school(engine["school"], found, [*features, *engine["late"][hour]], date, hour, sky)
    return max(-ENGINE_MOST, min(ENGINE_MOST, found))


def sky_hours(forecast, offset):
    """{Unix time: the values of SKY} from the answer of forecast_url, the hours just gone too; the wind there is in m/s."""
    rows = [r for part in ("past_hourly", "hourly") for r in json_rows((forecast or {}).get(part), {k: k for k in SKY}, offset, "time")]
    return {r["time"]: [r[k] if r[k] is None or k != "wind_speed_10m" else r[k] * 3.6 for k in SKY] for r in rows}


def own_hours(learnt, models, hourly, offset, sky=None):
    """[{time, temperature}] of our forecast by the hour; empty when it is not better there. sky: of sky_hours."""
    if not learnt:
        return []
    at = {local_ts(t, offset): i for i, t in enumerate(models.get("time") or [])}
    out = []
    for row in hourly:
        i, hour = at.get(row["time"]), int((row["time"] + offset) // 3600 % 24)
        said = {"best_match": row["temperature"], **{m: None if i is None else column(models, f"temperature_2m_{m}", i) for m in (*COMPARED, *EXTRA)}}
        engine = learnt.get("engine")
        found = [(said[m] - bias[hour], w) for m, (bias, w) in (engine or learnt)["models"].items() if said.get(m) is not None]
        if len(found) >= 3:
            ours = sum(v * w for v, w in found) / sum(w for _, w in found)
            if engine:
                ours += engine_correction(engine, [None if said.get(m) is None else said[m] - bias[hour] for m, (bias, _) in engine["models"].items()], ours, hour, local_date_of(row["time"], offset), (sky or {}).get(row["time"]))
            out.append({"time": row["time"], "temperature": round(ours, 1)})
    return out


def own_forecast(learnt, models, daily, hourly=(), offset=0, sky=None):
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
    return {"own": {**{k: learnt[k] for k in ("station", "days", "error", "open_meteo")}, "list": own, "hours": own_hours(learnt.get("hours"), models.get("hourly") or {}, hourly, offset, sky)} if own else None, "rain_check": checks["rain"] or None, "snow_check": checks["snow"] or None}


def fresh_basis(learnt, models, past, out, offset, sky=None):
    """{fresh: {station, weights, hours}} for Places.document, which knows the thermometers; {} when taking off the mistake of now has not helped here."""
    ours = bool((out["own"] or {}).get("hours"))
    weights = (learnt.get("fresh") or {}).get("own" if ours else "model")
    if not weights:
        return {}
    gone = [{"time": h["time"], "temperature": h["temperature"]} for h in json_rows(past, {"temperature_2m": "temperature"}, offset, "time")]
    rows = gone[-FRESH_HOURS - 1:] + [{"time": h["time"], "temperature": h["temperature"]} for h in out["hourly"][:FRESH_HOURS + 2]]
    return {"fresh": {"station": learnt["station"], "weights": weights, "hours": own_hours(learnt["hours"], models.get("hourly") or {}, rows, offset, sky) if ours else rows}}


def collect_past(place, stations, airport):
    """Keeps in DATA_DIR what was promised for the stations and what they saw; the engine learns from it. The second thermometer is asked only
    when the first has no full days (an airport closed at night)."""
    known = TAUGHT.lessons(place["id"])
    for s in {s["id"]: s for s in ([airport] if airport else []) + (stations if not known["days"] else [x for x in stations if x["id"] == known["station"]] or stations)}.values():
        PAST.collect(s, place["timezone"])
    return True
