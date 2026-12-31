"""The neural network of the service: small networks taught once on years of forecasts and of airport reports, see README.md, "School".

They do not make weather of their own: they correct the temperature of an hour and the chance of rain of a day. What they learnt is in weather_school.json, written by
tools/teach_school.py. Every night weather_engine.py checks them on fresh days and hands the exporter those that help. Only arithmetic here: no network, no database.
"""
import functools
import json
import math
import os
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from weather_common import AMOUNT_TRACE, average, log, logistic, mean_amount

SCHOOL_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "weather_school.json")


@functools.cache
def read_school():
    """{"temperature": {airport: networks}, "rain": {airport: networks}}; {} without the file: the engine works by itself."""
    try:
        with open(SCHOOL_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError) as e:
        log(f"school: {type(e).__name__}: {e}")
        return {}


def taught(what, station):
    """The networks of an airport for "temperature" or "rain", None = it was not taught there."""
    return (read_school().get(what) or {}).get(str(station))


def season(date):
    """Where the day stands in the year, on a circle."""
    turn = datetime.fromisoformat(date).toordinal() / 365.25 * 2 * math.pi
    return [math.sin(turn), math.cos(turn)]


def nets_say(school, values):
    """The mean of small networks with one layer. school: {mean, width, nets: [{into, shift, out, line, start}]}."""
    x = [max(-4.0, min(4.0, (v - m) / w)) for v, m, w in zip(values, school["mean"], school["width"])]
    return average([net["start"] + sum(k * v for k, v in zip(net["line"], x))
                    + sum(k * math.tanh(b + sum(w * v for w, v in zip(row, x))) for k, b, row in zip(net["out"], net["shift"], net["into"])) for net in school["nets"]])


def rain_signs(amounts, date):
    """What the network of the rain looks at. amounts: mm a day by LEARN_FROM + EXTRA, None where a model is silent; None when too few of them speak."""
    mean = mean_amount(amounts)
    if mean is None:
        return None
    said = [mean if v is None else max(0.0, v) for v in amounts]
    return [*(math.log(v + AMOUNT_TRACE) for v in (mean, *said)), *(sum(v >= least for v in said) / len(said) for least in (0.2, 1)), *season(date)]


def net_chance(school, amounts, date):
    """%, None without a network or enough models."""
    signs = rain_signs(amounts, date) if school else None
    return None if signs is None else 100 * logistic(nets_say(school, signs))


# What the networks of Cyprus see besides: the sky of Open-Meteo for the hour (wind in km/h) and where the sun stands. The sun by itself says no more than the date and the
# hour do; together with the clouds it tells how much the ground warms by day and cools at night.
SKY = ("relative_humidity_2m", "cloud_cover", "wind_speed_10m", "wind_direction_10m", "pressure_msl", "shortwave_radiation")


def sun(school, date, hour):
    """(sine of the height of the sun in the middle of the hour that has just gone, hours of daylight). school: at = [latitude, longitude], zone."""
    here = datetime.fromisoformat(f"{date}T{hour:02}:00").replace(tzinfo=ZoneInfo(school["zone"])).astimezone(timezone.utc)
    day, (latitude, longitude) = here.timetuple().tm_yday, school["at"]
    turn, up = 2 * math.pi * (day - 81) / 365, math.radians(latitude)
    tilt = math.radians(23.44) * math.sin(turn)
    minutes = 9.87 * math.sin(2 * turn) - 7.53 * math.cos(turn) - 1.5 * math.sin(turn)  # the clock of the sun is not even
    noon = (here.hour - 0.5 + longitude / 15 + minutes / 60 - 12) * math.pi / 12
    return (math.sin(up) * math.sin(tilt) + math.cos(up) * math.cos(tilt) * math.cos(noon),
            24 / math.pi * math.acos(max(-1.0, min(1.0, -math.tan(up) * math.tan(tilt)))))


def sky_signs(school, date, hour, sky):
    """sky: the values of SKY."""
    humidity, cloud, wind, direction, pressure, light = sky
    height, daylight = sun(school, date, hour)
    day, clear, way = max(0.0, height), 1 - cloud / 100, math.radians(direction)
    night = clear if height < 0 else 0.0
    return [height, day, daylight, humidity, cloud, wind, wind * math.sin(way), wind * math.cos(way), pressure, light,
            day * clear, night, night / (1 + wind / 5), min(1.2, light / (1000 * day + 30)) if day > 0.05 else 0.0]


def with_school(school, found, features, date, hour=0, sky=None):
    """The mean of the linear model, which knows the last months, and of the network, which knows the years. school: of the airport, None = the linear model alone;
    so it is too when the network looks at the sky (it has `at`) and the sky is not known."""
    if not school or "at" in school and (sky is None or None in sky):
        return found
    return (found + nets_say(school, [*features, *season(date), *(sky_signs(school, date, hour, sky) if "at" in school else ())])) / 2
