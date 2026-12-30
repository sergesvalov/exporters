"""Readers of the national services, airports, stations and air quality networks: an answer of a source -> what the exporter gives out."""
import csv
import io
import html
import json
import math
import re
import threading
import time
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

from weather_common import (
    AIR_DAILY, CYPRUS_AIR_URL, DUST_HIGH, FEED_ACCEPT, FOOT, GEORGIA_AIR_URL, H, IMS_URL, INTERVALS, KKTC_URL, KNOT, LEVELS, METAR_STATION, METAR_URL,
    METEOALARM_AREAS, METEOALARM_URL, OKTAS, PLACES, PM10_HIGH, ROSHYDROMET_URL, SEVERITY_LEVELS, SILAM_GLOBAL_URL, SILAM_URL, STATUTE_MILE,
    SYNOP_URL, TRANSLATE_URL, Values, column, http_get, log, no_metrics, number, scaled, waves)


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
