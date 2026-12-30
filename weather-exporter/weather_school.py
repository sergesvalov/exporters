"""The neural network of the service: small networks taught once on years of forecasts and of airport reports, see README.md, "School".

They do not make weather of their own: they correct the temperature of an hour and the chance of rain of a day. What they learnt is in weather_school.json, written by
tools/teach_school.py. Every night weather_engine.py checks them on fresh days and hands the exporter those that help. Only arithmetic here: no network, no database.
"""
import functools
import json
import math
import os
from datetime import datetime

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


def with_school(school, found, features, date):
    """The mean of the linear model, which knows the last months, and of the network, which knows the years. school: of the airport, None = the linear model alone."""
    return (found + nets_say(school, [*features, *season(date)])) / 2 if school else found
