"""Teaches the small neural networks of weather_school.json on years of forecasts and of airport reports. Run by hand, about once a year; needs numpy.

    python tools/teach_school.py fetch <folder> --config config.json --since 2024-03-01 --until 2026-08-31
    python tools/teach_school.py teach <folder> --config config.json --until 2026-08-31

`fetch` asks the sources slowly, one request at a time with random pauses, and goes on where it was stopped. Leave the last months out (--until): the engine
checks the networks on days they have not seen. The signs they look at come from weather_engine.py and weather_school.py, so they are the same in the service.
"""
import argparse
import glob
import json
import os
import random
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ProcessPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
import weather_engine as we  # noqa: E402
import weather_forecast as wf  # noqa: E402
import weather_school as ws  # noqa: E402

ZONES = {"LC": "Asia/Nicosia", "LL": "Asia/Jerusalem", "UD": "Asia/Yerevan", "UG": "Asia/Tbilisi", "UN": "Asia/Novosibirsk", "UR": "Europe/Moscow", "UU": "Europe/Moscow"}
SKY_OF = "LC"  # the airports of Cyprus: their networks look at the sky and the sun too; elsewhere they were left as they are
WINDOW = 90  # days in one request
FULL_DAY = 14  # hours with a report: fewer say nothing about a dry day
FIRST_CASES = 60  # days of rain before an airport counts


def airports(config):
    return [s for s in json.loads(Path(config).read_text(encoding="utf-8"))["stations"] if str(s["id"])[:2] in ZONES]


def fetch(folder, config, since, until):
    stations = airports(config)

    def get(name, url):
        path = Path(folder, name)
        if path.exists():
            return
        for wait in (60, 300, 900, 0):
            try:
                with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "weather-school/1.0"}), timeout=200) as r:
                    path.write_bytes(r.read())
                print(name, path.stat().st_size, flush=True)
                break
            except OSError as e:
                if getattr(e, "code", 0) in (401, 403) or not wait:
                    raise
                print(name, e, flush=True)
                time.sleep(wait)
        time.sleep(random.uniform(6, 16))
    for s in stations:
        a, b = since - timedelta(days=1), until + timedelta(days=2)
        get(f"{s['id']}.csv", wf.PAST_METAR_URL + "?" + urllib.parse.urlencode({
            "station": s["id"], "data": ["tmpc", "wxcodes"], "tz": "Etc/UTC", "format": "onlycomma", "latlon": "no", "missing": "M", "trace": "T", "report_type": [3, 4],
            "year1": a.year, "month1": a.month, "day1": a.day, "year2": b.year, "month2": b.month, "day2": b.day}, doseq=True))
        a = since
        while a <= until:
            b = min(until, a + timedelta(days=WINDOW))
            what = {"latitude": s["latitude"], "longitude": s["longitude"], "timezone": ZONES[s["id"][:2]], "start_date": a, "end_date": b}
            get(f"{s['id']}_{a}.json", wf.PAST_FORECASTS_URL + "?" + urllib.parse.urlencode({
                **what, "hourly": "temperature_2m_previous_day1,precipitation_previous_day1", "models": ",".join(we.MODELS)}))
            if s["id"].startswith(SKY_OF):
                get(f"sky_{s['id']}_{a}.json", wf.PAST_FORECASTS_URL + "?" + urllib.parse.urlencode({**what, "hourly": ",".join(f"{k}_previous_day1" for k in ws.SKY)}))
            a = b + timedelta(days=1)


def read(job):
    """(station, [signs, what was left of our mistake] of the temperature, [signs, did it rain])."""
    folder, station, until, eyes = job
    zone, hourly, sky = ZONES[station[:2]], {}, {}
    for path in sorted(glob.glob(f"{folder}/{station}_*.json")):
        for k, v in json.loads(Path(path).read_text())["hourly"].items():
            hourly.setdefault(k, []).extend(v)
    for path in sorted(glob.glob(f"{folder}/sky_{station}_*.json")) if eyes else ():
        for k, v in json.loads(Path(path).read_text())["hourly"].items():
            sky.setdefault(k, []).extend(v)
    for k in sky:
        if k != "time":
            said = dict(zip(sky["time"], sky[k]))
            hourly[k] = [said.get(t) for t in hourly["time"]]
    reports = wf.read_past_metar(Path(folder, station + ".csv").read_text())
    pupil = we.Pupil(station, {"hourly": hourly}, we.hours_seen(reports, zone))
    warm = []
    for n, h, x, y in pupil.rows:
        day, seen_sky = pupil.days[n], pupil.sky[pupil.days[n]][h]
        if day <= until and not (eyes and None in seen_sky):
            warm.append(([*x, *ws.season(day), *(ws.sky_signs(eyes, day, h, seen_sky) if eyes else ())], y))
    seen, rain = {}, []
    for at, (_, weather) in reports.items():
        here = datetime.fromisoformat(at).replace(tzinfo=timezone.utc).astimezone(ZoneInfo(zone))
        hours = seen.setdefault(here.date().isoformat(), {})
        hours[here.hour] = hours.get(here.hour, False) or we.rained(weather)
    for i in range(0, len(hourly["time"]) - 23, 24):
        day = hourly["time"][i][:10]
        sums = [None if None in (v := hourly[f"precipitation_previous_day1_{m}"][i:i + 24]) else sum(v) for m in we.MODELS]
        signs = ws.rain_signs(sums, day)
        if signs and day <= until and len(seen.get(day, ())) >= FULL_DAY:
            rain.append((signs, any(seen[day].values())))
    return station, warm, rain


def net(X, y, seed, hidden, epochs, batch, pull, chance, straight):
    """One layer of tanh taught by Adam. chance: y is 0 or 1 and the answer a logit; otherwise large mistakes are cut to 1.5 degrees. straight: a linear path beside the layer."""
    import numpy as np
    rnd, k, step = np.random.default_rng(seed), X.shape[1], 3e-3
    P = [rnd.normal(0, 1 / np.sqrt(k), (k, hidden)), np.zeros(hidden), rnd.normal(0, 0.05, (hidden, 1)), np.zeros(1), np.zeros((k, 1))]
    if chance:
        P[3][0] = np.log(y.mean() / (1 - y.mean()))
    m, v, t = [np.zeros_like(p) for p in P], [np.zeros_like(p) for p in P], 0
    for _ in range(epochs):
        for ix in np.array_split(rnd.permutation(len(X)), max(1, len(X) // batch)):
            x, h = X[ix], np.tanh(X[ix] @ P[0] + P[1])
            said = (h @ P[2] + x @ P[4] + P[3])[:, 0]
            miss = 1 / (1 + np.exp(-np.clip(said, -30, 30))) - y[ix] if chance else np.clip(said - y[ix], -1.5, 1.5)
            d, t = miss[:, None] / len(ix), t + 1
            back = d @ P[2].T * (1 - h * h)
            for i, g in enumerate((x.T @ back, back.sum(0), h.T @ d, d.sum(0), x.T @ d)):
                if i == 4 and not straight:
                    continue
                m[i], v[i] = 0.9 * m[i] + 0.1 * g, 0.999 * v[i] + 0.001 * g * g
                P[i] = P[i] - step * (m[i] / (1 - 0.9 ** t) / (np.sqrt(v[i] / (1 - 0.999 ** t)) + 1e-8) + (pull * P[i] if i in (0, 2, 4) else 0))
    return P


def scale(X):
    import numpy as np
    mean, width = X.mean(0), X.std(0) + 1e-6
    return mean, width, np.clip((X - mean) / width, -4, 4)


def tidy(values):
    import numpy as np
    return np.round(np.asarray(values, float), 4).tolist()


def packed(P, own=None):
    """own: the column of the airport among the signs; for one airport it is a constant."""
    n = len(P[0]) if own is None else own[1]
    shift, start = (P[1], P[3][0]) if own is None else (P[1] + P[0][n + own[0]], P[3][0] + P[4][n + own[0], 0])
    return {"into": tidy(P[0][:n].T), "shift": tidy(shift), "out": tidy(P[2][:, 0]), "line": tidy(P[4][:n, 0]), "start": tidy(start)}


def teach_temperature(job):
    """Two networks for an airport: its places have weather of their own."""
    import numpy as np
    station, rows, eyes = job
    mean, width, Z = scale(np.array([x for x, _ in rows]))
    y = np.array([v for _, v in rows])
    return station, {**eyes, "mean": tidy(mean), "width": tidy(width), "nets": [packed(net(Z, y, seed, 16, 12, 256, 1e-2, False, False)) for seed in range(2)]}


def teach(folder, config, until):
    import numpy as np
    eyes = {s["id"]: {"at": [s["latitude"], s["longitude"]], "zone": ZONES[SKY_OF]} for s in airports(config) if s["id"].startswith(SKY_OF)}
    stations = sorted(Path(p).stem for p in glob.glob(f"{folder}/*.csv"))
    with ProcessPoolExecutor(4) as pool:
        found = list(pool.map(read, [(folder, s, until, eyes.get(s, {})) for s in stations]))
        temperature = dict(pool.map(teach_temperature, [(s, warm, eyes.get(s, {})) for s, warm, _ in found if warm]))
    wet = [(s, rows) for s, _, rows in found if len(rows) >= FIRST_CASES]
    mean, width, Z = scale(np.array([x for _, rows in wet for x, _ in rows]))
    own = np.repeat(np.eye(len(wet)), [len(rows) for _, rows in wet], axis=0)  # one for all, each row says which airport it is
    y = np.array([float(v) for _, rows in wet for _, v in rows])
    nets = [net(np.hstack([Z, own]), y, seed, 10, 60, 128, 2e-2, True, True) for seed in range(3)]
    rain = {s: {"mean": tidy(mean), "width": tidy(width), "nets": [packed(P, (i, len(mean))) for P in nets]} for i, (s, _) in enumerate(wet)}
    doc = {"taught_until": until, "temperature": temperature, "rain": rain}
    (HERE / "weather_school.json").write_text(json.dumps(doc, separators=(",", ":")), encoding="utf-8")
    print(f"{len(temperature)} airports, {sum(len(w) for _, w, _ in found)} hours; rain {len(rain)} airports, {len(y)} days, {y.mean():.0%} wet")


if __name__ == "__main__":
    args = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    args.add_argument("what", choices=("fetch", "teach"))
    args.add_argument("folder")
    args.add_argument("--config", default="config.json")
    args.add_argument("--since", type=date.fromisoformat, default=date(2024, 3, 1))
    args.add_argument("--until", type=date.fromisoformat, default=date.today() - timedelta(days=120))
    a = args.parse_args()
    fetch(a.folder, a.config, a.since, a.until) if a.what == "fetch" else teach(a.folder, a.config, str(a.until))
