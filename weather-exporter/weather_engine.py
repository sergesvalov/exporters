#!/usr/bin/env python3
"""The part of the weather exporter that learns. It never speaks to the internet: the exporter collects into DATA_DIR, this process
reads that, once a night and after a start, and writes what it has learnt to DATA_DIR/engine/engine.db:

  taught  documents for the exporter: `place:<id>` (usual mistakes of the models, chances of rain, the correction of the engine), `radar`, `report`;
  hours   the archive: what was forecast for an hour the day before and what the thermometer showed; never thrown away;
  nights  how wrong Open-Meteo, our forecast and the engine have been, night by night.

Nothing is used that has not been better on days it had not seen; when the engine stops or gets worse, the forecast is as it was without it.
Only the standard library.
"""
import base64
import bisect
import contextlib
import gzip
import json
import math
import os
import re
import sqlite3
import time
import zlib
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import weather_common as wx
from weather_common import DAY, ENGINE_DB, HOME, PLACES, RADAR, STATIONS, AMOUNT_TRACE, average, column, log, logistic, mean_amount, place_info, read_kept
from weather_forecast import (
    EXTRA, FRESH_HOURS, LEARN_DAYS, LEARN_FROM, RAIN_RADIUS, SNOWY, WET, along, chance_by_amount, chance_of, nearest, thermometers)
from weather_radar import RADARS, RADAR_FEW, RADAR_PROMISE, RADAR_RULES, radar_expected, wet_cells
from weather_school import SKY, net_chance, taught, with_school

TEAMS = (LEARN_FROM, (*LEARN_FROM, EXTRA[0]), (*LEARN_FROM, *EXTRA))
FULL_DAY, FULL_DAY_SYNOP = 20, 7  # hours with a report in a day; many stations report once in three hours
USUAL_DAYS = 30  # the usual mistake changes with the season
FIRST_DAYS = 21  # nothing is said before
CHECKED_DAYS = 30  # and nothing is shown until so many days have been checked
BETTER = 0.1  # shown only when it is wrong by a tenth (and by 0.1 degrees) less than Open-Meteo
CHANCE_STEPS = (0, 5, 15, 30, 50, 70, 90, 101)  # %: chances alike are counted together
CHANCE_PERIODS = {"hour": (1, 10), "half": (12, 4), "day": (24, 4)}  # hours; and as many cases more in which the forecast was right as it is
CHANCE_FIRST = 30  # days
CHANCE_DRY = 15  # %: when it "rains" more often than that on dry days, the airport counts single snowflakes, which are no weather for people
CHANCE_BETTER = 0.95  # the counted chance is shown when its error (Brier) has been this much smaller
FRESH_PROOF = 3  # and has to have been useful in the first of them
FRESH_CASES = 100
FRESH_TRUST = 0.9  # it is learnt from the forecasts of the day before, today's are fresher and less wrong
SNOW = re.compile("SN|SG|PL")
RAIN = re.compile("RA|DZ|SN|TS|SG|PL|GR|GS|UP")
RADAR_LEARN_DAYS = 120  # the rule and the check read only these: all of them would fill the memory
RADAR_ECHO_SHARE, RADAR_ECHO_TIMES, RADAR_ECHO_DAYS = 0.05, 5, 2  # a cell is a hill when it is "wet" in so many of the pictures without rain, on several days
RADAR_ECHO_LEARN_DAYS = 30
RADAR_RAINS = 10  # and as many warnings: before that the first rule is kept
RADAR_LEARN_SECONDS = 6 * 3600
RADAR_GRACE = 30  # minutes: the airport reports only twice an hour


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


def rained(weather):
    return bool(RAIN.search(re.sub(r"\bVC\w+", "", weather)))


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


# --- The chance of rain -----------------------------------------------------------------------------------------------
def chance_lessons(hourly, reports, zone, station=""):
    """{hour, half, day: table}: for an hour, for half a day and for a day; None where counting has not been better than the model itself.
    amount: the curve of the day by the rain of all the models, None where it has not been better still.
    net: the network of weather_school.json for this airport, there when its mean with what people would see otherwise has been better again."""
    said, seen, amounts, school = {}, {}, {}, taught("rain", station)
    for i, when in enumerate(hourly.get("time") or []):
        for m in (*LEARN_FROM, *EXTRA):
            mm = column(hourly, f"precipitation_previous_day1_{m}", i)
            if mm is not None:
                amounts.setdefault(when[:10], {}).setdefault(m, []).append(mm)
    by_model = {d: [sum(v) if len(v := x.get(m, ())) >= 23 else None for m in (*LEARN_FROM, *EXTRA)] for d, x in amounts.items()}
    amounts = {d: mean_amount(x) for d, x in by_model.items()}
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
        raw, counted, table, together, curve, tables, curves = [], [], [], [], None, {}, {}
        rained_on = [(d, amounts[d], y) for d, _, y in cases if name == "day" and amounts.get(d) is not None]
        for i, date in enumerate(dates[CHANCE_FIRST:]):
            if i % 7 == 0:
                table = chance_table([(p, y) for d, p, y in cases if d < date], more)
                past = [(mm, y) for d, mm, y in rained_on if d < date]
                curve = amount_curve(past) if len(past) >= CHANCE_FIRST else None
            tables[date], curves[date] = table, curve
            for _, p, y in (c for c in cases if c[0] == date):
                raw.append((p / 100 - y) ** 2)
                counted.append((chance_of(table, p) / 100 - y) ** 2)
                if curve and amounts.get(date) is not None:
                    together.append((chance_by_amount(curve, amounts[date]) / 100 - y) ** 2)
        whole = chance_table([c[1:] for c in cases], more)
        proven = len(dates) >= CHANCE_FIRST + CHECKED_DAYS and sum(counted) < CHANCE_BETTER * sum(raw)
        out[name] = whole if proven and whole[0][1] <= CHANCE_DRY else None
        if name == "day":
            out["amount"], out["net"] = None, None
            if len(dates) >= CHANCE_FIRST + CHECKED_DAYS and len(together) == len(raw):
                shown = sum(counted) if out["day"] else sum(raw)  # what people would see otherwise
                curve = amount_curve([c[1:] for c in rained_on])
                if curve and sum(together) < CHANCE_BETTER * shown and chance_by_amount(curve, 0) <= CHANCE_DRY:
                    out["amount"] = curve
            if school and len(dates) >= CHANCE_FIRST + CHECKED_DAYS:
                def usual(date, p, now=False):
                    """What people would see without the network, %."""
                    if out["amount"]:
                        return chance_by_amount(out["amount"] if now else curves[date], 0.0 if now else amounts[date])
                    return chance_of(whole if now else tables[date], p) if out["day"] else p
                checked = [(usual(d, p), net_chance(school, by_model[d], d), y) for d, p, y in cases if d in curves and amounts.get(d) is not None]
                before, after = (sum((said / 100 - y) ** 2 for said, y in rows) for rows in ([(a, y) for a, _, y in checked], [((a + b) / 2, y) for a, b, y in checked]))
                dry = (usual(None, 0, now=True) + net_chance(school, [0.0] * len(MODELS), dates[-1])) / 2
                if len(checked) >= CHECKED_DAYS and after < CHANCE_BETTER * before and dry <= CHANCE_DRY:
                    out["net"] = school
    return out


# --- The engine: our forecast by the hour is corrected once more by what its mistakes have in common ------------------------
# A linear model with a pull to zero (ridge), one for all stations together and one for each, their mean is used. Boosted trees and a small neural
# network were tried on the same 20 stations (2026-12-30): 0.90 degrees too, and they need libraries. Without the engine it is 0.93, Open-Meteo has 1.17.
MODELS = (*LEARN_FROM, *EXTRA)
LEVEL_DAYS = 7  # warmer or colder than in the days before
EVENING = 17  # what is known of the day before, when the forecast for tomorrow is made
PULL_ALL, PULL_ONE = 2000, 400
ENGINE_CASES = 150  # hours of a station before it has a model of its own
ENGINE_STEP = 7  # days: in the check the model is learnt anew as often
ENGINE_CHECK = 35  # the last days of the check decide
ENGINE_BETTER = 0.02  # it is used where it has been wrong by so much less than our forecast without it (a share)
ENGINE_NIGHTS = 14  # and only after so many nights of its own work


def day_shape(hour):
    turn = hour / 12 * math.pi
    return [math.sin(turn), math.cos(turn), math.sin(2 * turn), math.cos(2 * turn)]


def ridge(rows, pull):
    """[(features, value)] -> (weights, constant)."""
    n, k = len(rows), len(rows[0][0])
    middle = [sum(x[i] for x, _ in rows) / n for i in range(k)]
    width = [math.sqrt(sum((x[i] - middle[i]) ** 2 for x, _ in rows) / n) or 1.0 for i in range(k)]
    mean = sum(y for _, y in rows) / n
    table = [[0.0] * (k + 1) for _ in range(k)]
    for x, y in rows:
        z, y = [(v - m) / w for v, m, w in zip(x, middle, width)], y - mean
        for i, zi in enumerate(z):
            line = table[i]
            line[k] += zi * y
            for j in range(i, k):
                line[j] += zi * z[j]
    for i in range(k):
        for j in range(i):
            table[i][j] = table[j][i]
        table[i][i] += pull
    for i in range(k):  # Gauss; the pull keeps the diagonal away from zero
        for j in range(i + 1, k):
            f = table[j][i] / table[i][i]
            for c in range(i, k + 1):
                table[j][c] -= f * table[i][c]
    found = [0.0] * k
    for i in reversed(range(k)):
        found[i] = (table[i][k] - sum(table[i][j] * found[j] for j in range(i + 1, k))) / table[i][i]
    weights = [f / w for f, w in zip(found, width)]
    return weights, mean - sum(w * m for w, m in zip(weights, middle))


class Pupil:
    """One station: hour by hour what our forecast said when only the days before were known, what the engine sees in it, and what was measured."""

    def __init__(self, station, forecasts, hours):
        self.station, self.hours = station, hours
        hourly, self.said, self.sky = forecasts.get("hourly") or {}, {}, {}  # sky: {day: {hour: the values of SKY}}
        for i, when in enumerate(hourly.get("time") or []):
            temps = [column(hourly, f"temperature_2m_previous_day1_{m}", i) for m in MODELS]
            if None not in temps[:len(LEARN_FROM)]:
                mean = average([t for t in temps if t is not None])
                self.said.setdefault(when[:10], {})[int(when[11:13])] = [mean if t is None else t for t in temps]
                self.sky.setdefault(when[:10], {})[int(when[11:13])] = [column(hourly, f"{k}_previous_day1", i) for k in SKY]
        self.days = [d for d in sorted(self.said) if len(self.said[d]) >= 23 and len(hours.get(d, ())) >= FULL_DAY_SYNOP - 1]
        self.miss = [[{h: self.said[d][h][m] - t for h, t in hours[d].items() if h in self.said[d]} for d in self.days] for m in range(len(MODELS))]
        self.rows, self.ours = [], {}  # [(day, hour, features, what is left)], {day: {hour: (what is left, our forecast)}}
        for n in range(FIRST_DAYS, len(self.days)):
            known, d = self.usual(n), self.days[n]
            self.ours[n] = {}
            for h, t in hours[d].items():
                if h in self.said[d]:
                    ours = self.mean(known, self.said[d][h], h)[1]
                    self.ours[n][h] = t - ours, ours
            for h in self.ours[n] if n >= FIRST_DAYS + 3 else ():
                each, ours = self.mean(known, self.said[d][h], h)
                self.rows.append((n, h, self.features(n, h, each, ours), hours[d][h] - ours))

    def usual(self, n):
        return [usual_hours([self.miss[m][i] for i in range(max(0, n - USUAL_DAYS), n)]) for m in range(len(MODELS))]

    @staticmethod
    def mean(known, temps, hour):
        each = [t - bias[hour] for t, (bias, _) in zip(temps, known)]
        return each, sum(t * w for t, (_, w) in zip(each, known)) / sum(w for _, w in known)

    def level(self, n):
        days = [average([o for _, o in self.ours[k].values()]) for k in range(n - LEVEL_DAYS, n) if self.ours.get(k)]
        return average(days) if days else None

    def left(self, n, hour):
        """What was left of our mistakes in the days before: of the last two, of the week, and at this time of the day."""
        last, older = self.ours.get(n - 1) or {}, self.ours.get(n - 2) or {}
        of = lambda values: average(values) if values else 0.0  # noqa: E731
        week = [x for k in range(n - LEVEL_DAYS, n - 1) for x, _ in (self.ours.get(k) or {}).values()]
        near = [x for h, (x, _) in last.items() if abs(h - hour) <= 1 and h <= EVENING] or [x for h, (x, _) in older.items() if abs(h - hour) <= 1]
        return [(of([x for h, (x, _) in last.items() if h <= EVENING]) + of([x for x, _ in older.values()])) / 2, of(week), of(near)]

    def features(self, n, hour, each, ours):
        level, middle = self.level(n), average(each)
        return [*(t - ours for t in each), math.sqrt(average([(t - middle) ** 2 for t in each])), 0.0 if level is None else ours - level, *day_shape(hour), *self.left(n, hour)]


def value_of(model, features):
    return model[1] + sum(w * f for w, f in zip(model[0], features))


def together(one, all_):
    """The mean of two linear models is a linear model."""
    return ([(a + b) / 2 for a, b in zip(one[0], all_[0])], (one[1] + all_[1]) / 2) if one else all_


def study(pupils):
    """{station: {ours, engine, open_meteo: mean mistakes of the last ENGINE_CHECK days, days, said: [(date, hour, measured, Open-Meteo, ours, engine)], model}}.
    In the check every week is told by what was known before it."""
    first, out = datetime.fromisoformat, {}
    pupils = [p for p in pupils if p.rows]
    if not pupils:
        return {}
    last = max(first(p.days[-1]) for p in pupils)

    def learn(before):
        """The models as of a date."""
        each = {p.station: [(x, y) for n, _, x, y in p.rows if first(p.days[n]) < before] for p in pupils}
        every = [r for rows in each.values() for r in rows]
        if len(every) < ENGINE_CASES:
            return {}
        common = ridge(every, PULL_ALL)
        return {s: together(ridge(rows, PULL_ONE) if len(rows) >= ENGINE_CASES else None, common) for s, rows in each.items()}
    said = {p.station: [] for p in pupils}
    for step in reversed(range(ENGINE_CHECK // ENGINE_STEP)):
        end = last - timedelta(days=step * ENGINE_STEP - 1)
        start = end - timedelta(days=ENGINE_STEP)
        models = learn(start)
        for p in pupils if models else ():
            for n, h, x, y in p.rows:
                if start <= first(p.days[n]) < end:
                    ours = p.ours[n][h][1]
                    said[p.station].append((p.days[n], h, round(ours + y, 1), p.said[p.days[n]][h][0], round(ours, 2), round(ours + with_school(taught("temperature", p.station), value_of(models[p.station], x), x, p.days[n], h, p.sky[p.days[n]][h]), 2)))
    models = learn(last + timedelta(days=1))
    for p in pupils:
        rows = said[p.station]
        if rows and p.station in models:
            miss = [round(average([abs(r[i] - r[2]) for r in rows]), 3) for i in (3, 4, 5)]
            out[p.station] = {"open_meteo": miss[0], "ours": miss[1], "engine": miss[2], "days": len({r[0] for r in rows}), "said": rows, "model": models[p.station]}
    return out


def engine_doc(pupil, model):
    """What the service needs for the hours to come: everything that does not depend on the new forecast is reckoned here."""
    n = len(pupil.days)
    weights, constant = model
    k = len(MODELS) + 2  # features that come from the forecast
    level = pupil.level(n)
    late = [[*day_shape(h), *pupil.left(n, h)] for h in range(24)]
    base = [round(constant + sum(w * f for w, f in zip(weights[k:], x)), 3) for x in late]
    school = taught("temperature", pupil.station)
    return {"models": dict(zip(MODELS, pupil.usual(n))), "weights": [round(w, 4) for w in weights[:k]], "level": None if level is None else round(level, 2), "base": base,
            **({"school": school, "late": [[round(v, 3) for v in x] for x in late]} if school else {})}


# --- The database -----------------------------------------------------------------------------------------------------
TABLES = """
CREATE TABLE IF NOT EXISTS taught (name TEXT PRIMARY KEY, at INTEGER, doc TEXT) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS hours (station TEXT, date TEXT, hour INTEGER, measured REAL, open_meteo REAL, ours REAL, engine REAL, night TEXT, PRIMARY KEY (station, date, hour)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS nights (night TEXT, station TEXT, days INTEGER, open_meteo REAL, ours REAL, engine REAL, used INTEGER, PRIMARY KEY (night, station)) WITHOUT ROWID;
"""


def open_db():
    path = os.path.join(wx.DATA_DIR, ENGINE_DB)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    db = sqlite3.connect(path, timeout=30)
    db.executescript(TABLES)
    return db


def teach(db, name, doc, now):
    db.execute("INSERT OR REPLACE INTO taught VALUES (?, ?, ?)", (name, int(now), json.dumps(doc, separators=(",", ":"))))


def kept(station, zone, now):
    """(forecasts, reports) of the last LEARN_DAYS: {"hourly": ...} and {UTC time: [temperature, weather]}; None = nothing is kept."""
    known = read_kept(f"stations/{station}.json.gz")
    if not known:
        return None
    since = time.strftime("%Y-%m-%d", time.gmtime(now - LEARN_DAYS * DAY))
    times = sorted(t for t in known["forecast"] if t >= since)
    names = dict.fromkeys(k for t in times for k in known["forecast"][t])
    return ({"hourly": {"time": times, **{k: [known["forecast"][t].get(k) for t in times] for k in names}}},
            {t: v for t, v in known["metar"].items() if t >= since})


def learn_place(place, read):
    """The lessons of a place. read(station) -> (lessons, days seen, forecasts, reports) or None.
    stations: whose temperature teaches, the next one only when the one before has no full days; the rain is that of the airport."""
    stations, airport = thermometers(place), nearest(place, RAIN_RADIUS, False)
    out = {}
    if airport and (found := read(airport)):
        out.update(rain=found[0]["rain"], snow=found[0]["snow"], chances=chance_lessons(found[2]["hourly"], found[3], place["timezone"], airport["id"]))
    for s in stations:
        if found := read(s):
            out.update({k: found[0][k] for k in ("station", "days", "error", "open_meteo", "models", "hours", "fresh")}, seen=found[1])
            if found[0]["days"]:
                break
    return out


def night(db, places, now):
    """Learns everything about the temperature and the chance of rain. Returns how many stations use the engine."""
    today, read, pupils = time.strftime("%Y-%m-%d", time.localtime(now)), {}, {}

    def of(zone):
        def one(station):
            name = str(station["id"])
            if name not in read:
                found = kept(name, zone, now)
                if found:
                    forecasts, reports = found
                    sparse, hours = name.isdigit(), hours_seen(reports, zone)
                    seen = {} if sparse else days_seen(reports, zone)
                    pupils[name] = Pupil(name, forecasts, hours)
                    found = lessons(forecasts, seen, station["id"], hours, sparse), None if sparse else seen, forecasts, reports
                read[name] = found
            return read[name]
        return one
    docs = {p["id"]: learn_place(p, of(p["timezone"])) for p in places}
    found = study(list(pupils.values()))
    with db:
        used = set()
        for station, x in found.items():
            db.executemany("INSERT OR IGNORE INTO hours VALUES (?, ?, ?, ?, ?, ?, ?, ?)", [(station, *row, today) for row in x["said"]])
            worked = db.execute("SELECT count(*) FROM nights WHERE station = ? AND night < ?", (station, today)).fetchone()[0]
            better = x["ours"] - x["engine"] >= ENGINE_BETTER * x["ours"]
            if better and worked >= ENGINE_NIGHTS:
                used.add(station)
            db.execute("INSERT OR REPLACE INTO nights VALUES (?, ?, ?, ?, ?, ?, ?)", (today, station, x["days"], x["open_meteo"], x["ours"], x["engine"], station in used))
        for place, doc in docs.items():
            if doc:
                station = str(doc.get("station") or "")
                if doc.get("hours") and station in used:
                    doc["hours"] = {**doc["hours"], "error": round(found[station]["engine"], 2), "engine": engine_doc(pupils[station], found[station]["model"])}
                    left = {datetime.fromisoformat(d).toordinal() * 24 + h: engine - seen for d, h, seen, _, _, engine in found[station]["said"]}
                    doc["fresh"] = {**(doc.get("fresh") or {}), "own": fresh_weights(left)}
                teach(db, f"place:{place}", doc, now)
        teach(db, "report", {"at": int(now), **report(db, places, docs, today)}, now)
    return len(used)


def report(db, places, docs, today):
    """How the engine has done, for people: the last night by the places, and a week before for comparison."""
    rows = {s: x for s, *x in db.execute("SELECT station, days, open_meteo, ours, engine, used FROM nights WHERE night = ?", (today,))}
    before = {s: x for s, *x in db.execute("SELECT station, open_meteo, ours, engine FROM nights WHERE night = (SELECT max(night) FROM nights WHERE night <= date(?, '-7 days'))", (today,))}
    out = []
    for p in places if len(places) == 1 else [p for p in places if p["id"]]:
        station = str(docs[p["id"]].get("station") or "")
        if station in rows:
            days, theirs, ours, engine, used = rows[station]
            out.append({"place": p["id"], "station": station, "days": days, "open_meteo": theirs, "ours": ours, "engine": engine, "used": bool(used),
                        "shown": bool(docs[p["id"]].get("hours")), "rain_network": bool((docs[p["id"]].get("chances") or {}).get("net")), "week_before": before.get(station)})
    return {"night": today, "nights": db.execute("SELECT count(DISTINCT night) FROM nights").fetchone()[0], "needed": ENGINE_NIGHTS, "places": out}


# --- The radar --------------------------------------------------------------------------------------------------------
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


def radar_rows(radar, now, ending=".points.jsonl.gz", days=RADAR_LEARN_DAYS):
    """What was expected (or the pictures) in the last days, oldest first; a broken line ends its day."""
    folder, first = os.path.join(wx.DATA_DIR, "radar", radar), time.strftime("%Y-%m-%d", time.gmtime(now - days * DAY))
    for name in sorted(os.listdir(folder)) if os.path.isdir(folder) else []:
        if name.endswith(ending) and name[:10] >= first:
            try:
                with gzip.open(os.path.join(folder, name), "rt", encoding="utf-8") as f:
                    yield from map(json.loads, f)
            except (OSError, EOFError, ValueError, zlib.error) as e:
                log(f"radar: {name}: {type(e).__name__}: {e}")


def radar_cases(rows, airports):
    """[(airport, what was expected, what was seen)]."""
    for point in airports:
        expected = [(at, *points[point][:3]) for at, _, points, *_ in rows if point in points]
        known = read_kept(f"stations/{point}.json.gz") if expected else None
        if known:
            yield (point, expected, [(int(datetime.strptime(t, "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc).timestamp()), rained(w or "")) for t, (_, w) in sorted(known["metar"].items())])


def learn_radar(db, now):
    """Hills that look like rain, the rule that has caught the most rains, how often a promised end came true. Every new map of the hills also goes to radar/echoes.jsonl."""
    airports = [str(s["id"]) for s in STATIONS if s.get("country", "") == "" and not str(s["id"]).isdigit()]
    row = db.execute("SELECT doc FROM taught WHERE name = 'radar'").fetchone()
    before = json.loads(row[0])["echoes"] if row else {}
    cases, ends, echoes = [], {"said": 0, "right": 0}, {}
    for radar in RADARS:
        rows = list(radar_rows(radar, now))
        cases += radar_cases(rows, airports)
        ends = {k: ends[k] + v for k, v in ends_score(rows).items()}
        echoes[radar] = [list(c) for c in sorted(ground_echoes((at, zlib.decompress(base64.b64decode(grid))) for at, grid in radar_rows(radar, now, ".grids.jsonl.gz", RADAR_ECHO_LEARN_DAYS)))]
        if echoes[radar] != before.get(radar, []):
            os.makedirs(os.path.join(wx.DATA_DIR, "radar"), exist_ok=True)
            with open(os.path.join(wx.DATA_DIR, "radar", "echoes.jsonl"), "a", encoding="utf-8") as f:
                f.write(json.dumps({"time": int(now), "radar": radar, "cells": echoes[radar]}, separators=(",", ":")) + "\n")
    check = {point: {name: radar_score([(at, radar_expected(rule, m, k)) for at, _, m, k in expected], seen) for name, rule in (("moving_here", (0, math.inf)), ("and_close", RADAR_RULES[0]))}
             for point, expected, seen in cases}
    with db:
        teach(db, "radar", {"rule": radar_rule([c[1:] for c in cases]), "ends": ends, "echoes": echoes, "check": check}, now)


# --- The work ---------------------------------------------------------------------------------------------------------
NIGHT_HOUR = 4  # by the clock of the server: the archives of the day before are there, nobody looks at the weather
LOOK_SECONDS = 600


def main():
    places = [HOME, *(place_info(p) for p in PLACES)]
    log(f"weather engine {wx.__version__}: {len(places)} places")
    done, radar_at, files = None, -math.inf, None
    while True:
        now = time.time()
        try:
            folder = os.path.join(wx.DATA_DIR, "stations")
            found = sorted(os.listdir(folder)) if os.path.isdir(folder) else []
            here = time.localtime(now)
            due = (here.tm_yday, True) if here.tm_hour >= NIGHT_HOUR else done or (here.tm_yday, False)
            with contextlib.closing(open_db()) as db:
                if found and (due != done or found != files):  # at night, after a start, and when a new station has come
                    started = time.monotonic()
                    log(f"learnt from {len(found)} stations in {{:.0f}} s, the engine is used at {night(db, places, now)}".format(time.monotonic() - started))
                    done, files = due, found
                if RADAR and now - radar_at >= RADAR_LEARN_SECONDS:
                    learn_radar(db, now)
                    radar_at = now
        except Exception as e:  # noqa: BLE001 - the service goes on with what was learnt before
            log(f"engine: {type(e).__name__}: {e}")
        time.sleep(LOOK_SECONDS)


if __name__ == "__main__":
    main()
