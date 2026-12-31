"""The learning process: is a mistake that the models share found, checked on unseen days, used only when it helps, and applied by the exporter as it was learnt."""
import contextlib
import gzip
import io
import json
import os
import random
import sys
import tempfile
import unittest
import unittest.mock
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from parts import wx  # noqa: E402
import weather_engine as we  # noqa: E402
import weather_school as ws  # noqa: E402

DAYS, FIRST = 95, datetime(2026, 9, 1)
NOW = (FIRST + timedelta(days=DAYS)).replace(tzinfo=timezone.utc).timestamp()
PLACE = dict(wx.HOME, id="x", timezone="UTC", latitude=10.0, longitude=10.0)


def world(seed, shared):
    """An archive of a station. The models differ by chance; with `shared` all are wrong together by how far two of them are apart."""
    rnd, forecast, metar = random.Random(seed), {}, {}
    for h in range(24 * DAYS):
        at = FIRST + timedelta(hours=h)
        if h % 24 == 0:
            swing = {m: rnd.gauss(0, 1.5) for m in we.MODELS}
        true = 15 + 5 * we.day_shape(at.hour)[0] + 3 * we.day_shape(h / 24 / 10)[1]
        forecast[f"{at:%Y-%m-%dT%H:%M}"] = {**{f"temperature_2m_previous_day1_{m}": round(true + swing[m], 2) for m in we.MODELS},
                                          **{f"{k}_previous_day1_{m}": 0 for m in we.MODELS for k in ("precipitation", "snowfall")}, "probability": 0}
        metar[f"{at:%Y-%m-%d %H:%M}"] = [round(true + (0.8 * (swing["gfs_seamless"] - swing["ecmwf_ifs025"]) if shared else 0) + rnd.gauss(0, 0.3), 1), ""]
    return {"forecast": forecast, "metar": metar}


class EngineTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = folder.name
        for name, value in (("DATA_DIR", self.folder), ("TAUGHT", wx.Taught())):
            patch = unittest.mock.patch.object(wx, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def keep(self, station, doc):
        os.makedirs(os.path.join(self.folder, "stations"), exist_ok=True)
        with gzip.open(os.path.join(self.folder, "stations", station + ".json.gz"), "wt", encoding="utf-8") as f:
            json.dump(doc, f)

    def test_ridge(self):
        rows = [((a, b), 3 * a - 2 * b + 5) for a in range(20) for b in range(20)]
        weights, constant = we.ridge(rows, 1e-6)
        for got, true in zip((*weights, constant), (3, -2, 5)):
            self.assertAlmostEqual(got, true, 3)
        self.assertLess(abs(we.ridge(rows, 1e6)[0][0]), 0.1, "a strong pull leaves the mean")
        self.assertEqual(we.ridge([((1.0,), 2.0)] * 5, 1), ([0.0], 2.0), "a feature that never changes")

    def test_nights(self):
        """The mistake is found on the first night, but used only after two weeks of the engine's own work, and no more once it is gone."""
        self.keep("AAAA", world(1, True))
        station = {"id": "AAAA", "latitude": 10.0, "longitude": 10.0}
        with unittest.mock.patch.object(we, "thermometers", lambda p: [station]), unittest.mock.patch.object(we, "nearest", lambda *a: station), contextlib.closing(we.open_db()) as db:
            self.assertEqual(we.night(db, [PLACE], NOW), 0)
            lesson = wx.TAUGHT.lessons("x")
            self.assertTrue(lesson["hours"] and "engine" not in lesson["hours"], "it works in silence at first")
            row = db.execute("SELECT open_meteo, ours, engine FROM nights").fetchone()
            self.assertLess(row[2], 0.7 * row[1])
            kept = db.execute("SELECT count(*), min(date), max(date) FROM hours").fetchone()
            self.assertTrue(kept[0] > 800, kept)
            for n in range(1, we.ENGINE_NIGHTS + 1):
                db.execute("INSERT OR IGNORE INTO nights VALUES (date('2026-12-04', ?), 'AAAA', 35, 1, 1, 0.9, 0)", (f"-{n} days",))
            db.commit()
            self.assertEqual(we.night(db, [PLACE], NOW + 3600), 1)
            self.assertEqual(db.execute("SELECT count(*) FROM hours").fetchone()[0], kept[0], "what is kept is not written anew")
            report = wx.TAUGHT.get("report")
            self.assertEqual((report["places"][0]["place"], report["places"][0]["used"], report["needed"]), ("x", True, we.ENGINE_NIGHTS))
            self.assertTrue(report["places"][0]["week_before"])
            self.applied(wx.TAUGHT.lessons("x")["hours"])
            self.keep("AAAA", world(2, False))
            self.assertEqual(we.night(db, [PLACE], NOW + 7200), 0, "it does not help any more")
            self.assertNotIn("engine", wx.TAUGHT.lessons("x")["hours"])

    def applied(self, hours):
        """The exporter gives what the engine itself would say about the next day."""
        doc, hour = world(1, True), 14
        pupil = we.Pupil("AAAA", *(lambda f, r: (f, we.hours_seen(r, "UTC")))(*we.kept("AAAA", "UTC", NOW)))
        n, temps = len(pupil.days), [20.0, 19.0, 21.5, 19.5, 20.5, 20.0]
        each, ours = pupil.mean(pupil.usual(n), temps, hour)
        model = we.study([pupil])["AAAA"]["model"]
        expected = ours + we.value_of(model, pupil.features(n, hour, each, ours))
        at = NOW + 86400 + hour * 3600
        models = {"time": [datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%dT%H:%M")], **{f"temperature_2m_{m}": [t] for m, t in zip(we.MODELS[1:], temps[1:])}}
        got = wx.own_hours(hours, models, [{"time": at, "temperature": temps[0]}], 0)[0]["temperature"]
        self.assertAlmostEqual(got, expected, delta=0.11)
        self.assertGreater(abs(expected - ours), 0.5, "the correction is seen")
        del models["temperature_2m_icon_seamless"]
        self.assertEqual(len(wx.own_hours(hours, models, [{"time": at, "temperature": temps[0]}], 0)), 1, "a model is silent")
        wild = {**hours, "engine": {**hours["engine"], "base": [50.0] * 24}}
        plain = {"models": hours["engine"]["models"]}
        said = {f"temperature_2m_{m}": [20.0] for m in we.MODELS[1:]}
        one = lambda h: wx.own_hours(h, {"time": models["time"], **said}, [{"time": at, "temperature": 20.0}], 0)[0]["temperature"]  # noqa: E731
        self.assertAlmostEqual(one(wild) - one(plain), wx.ENGINE_MOST, delta=0.11)
        self.assertTrue(doc)

    def test_the_school_is_used_where_it_helps(self):
        """The network joins the linear model, the exporter reckons the same, and without the file everything works as before."""
        signs = 17  # those of Pupil.features and two of the season
        flat = {"mean": [0] * signs, "width": [1] * signs, "nets": [{"into": [[0] * signs], "shift": [0], "out": [0], "line": [0] * signs, "start": 2.0}]}
        pupil = we.Pupil("AAAA", *(lambda f, r: (f, we.hours_seen(r, "UTC")))(*self.month()))
        model, n, temps = we.study([pupil])["AAAA"]["model"], len(pupil.days), [20.0, 19.0, 21.5, 19.5, 20.5, 20.0]
        each, ours = pupil.mean(pupil.usual(n), temps, 14)
        plain = wx.engine_correction(we.engine_doc(pupil, model), each, ours, 14, "2026-12-05")
        with unittest.mock.patch.object(ws, "read_school", lambda: {"temperature": {"AAAA": flat}}):
            doc = json.loads(json.dumps(we.engine_doc(pupil, model)))
            self.assertAlmostEqual(wx.engine_correction(doc, each, ours, 14, "2026-12-05"), (plain + 2) / 2, delta=0.01)
            self.assertAlmostEqual(ws.with_school(ws.taught("temperature", "AAAA"), 1.0, pupil.features(n, 14, each, ours), "2026-12-05"), 1.5)
            self.assertEqual(ws.with_school(ws.taught("temperature", "BBBB"), 1.0, [], "2026-12-05"), 1.0, "another airport")
            self.assertGreater(we.study([pupil])["AAAA"]["engine"], 0.5, "a network that is wrong by two degrees is seen in the check")

    def test_the_sky_of_cyprus(self):
        """A network with `at` looks at the sky and the sun, in the check and in the exporter alike; without the sky it keeps silent."""
        self.assertTrue(all(("at" in one) == (s[:2] == "LC") for s, one in ws.read_school()["temperature"].items()))
        paphos = {"at": [34.72, 32.48], "zone": "Asia/Nicosia"}
        (noon, summer), (night, winter), (morning, _) = (ws.sun(paphos, d, h) for d, h in (("2026-06-21", 13), ("2026-12-21", 0), ("2026-12-21", 7)))
        self.assertTrue(noon > 0.97 and night < -0.9 and -0.1 < morning < 0.1, (noon, night, morning))  # it rises at 6:50
        self.assertTrue(14.2 < summer < 14.6 and 9.5 < winter < 9.9, (summer, winter))
        sky = [50.0, 0.0, 5.0, 270.0, 1020.0, 0.0]
        signs = ws.sky_signs(paphos, "2026-12-21", 0, sky)
        self.assertEqual((signs[1], signs[10], signs[11], signs[13]), (0.0, 0.0, 1.0, 0.0), "a clear night")
        flat = {**paphos, "mean": [0] * 31, "width": [1] * 31, "nets": [{"into": [[0] * 31], "shift": [0], "out": [0], "line": [0] * 28 + [1, 0, 0], "start": 2.0}]}  # 2, and 3 on a clear night
        self.assertEqual([ws.with_school(flat, 1.0, [0.0] * 15, "2026-12-21", 0, s) for s in (sky, None, [None, *sky[1:]])], [2.0, 1.0, 1.0])
        kept = self.month()
        pupil = we.Pupil("AAAA", kept[0], we.hours_seen(kept[1], "UTC"))
        model, n, temps = we.study([pupil])["AAAA"]["model"], len(pupil.days), [20.0, 19.0, 21.5, 19.5, 20.5, 20.0]
        each, ours = pupil.mean(pupil.usual(n), temps, 0)
        with unittest.mock.patch.object(ws, "read_school", lambda: {"temperature": {"AAAA": flat}}):
            doc = json.loads(json.dumps(we.engine_doc(pupil, model)))
            plain, seen = (wx.engine_correction(doc, each, ours, 0, "2026-12-21", s) for s in (None, sky))
            self.assertAlmostEqual(seen, (plain + 3) / 2, delta=0.01)
            silent = we.study([pupil])["AAAA"]["engine"]
            kept[0]["hourly"].update({f"{k}_previous_day1": [v] * len(kept[0]["hourly"]["time"]) for k, v in zip(ws.SKY, sky)})
            self.assertGreater(we.study([we.Pupil("AAAA", kept[0], we.hours_seen(kept[1], "UTC"))])["AAAA"]["engine"], silent + 0.5, "it is judged as soon as the sky is there")
            self.assertIn("cloud_cover_previous_day1", wx.past_chances_url({"id": "AAAA", "latitude": 1, "longitude": 2}, "UTC"))
        self.assertNotIn("cloud_cover", wx.past_chances_url({"id": "BBBB", "latitude": 1, "longitude": 2}, "UTC"))
        self.assertIn("shortwave_radiation", wx.forecast_url())
        self.assertNotIn("shortwave_radiation", wx.forecast_url(dict(wx.HOME, id="ru-moscow")))
        block = lambda t, wind: {"time": [t], **{k: [1.0] for k in ws.SKY}, "wind_speed_10m": [wind]}  # noqa: E731
        self.assertEqual(wx.sky_hours({"past_hourly": block("2026-12-21T00:00", 10.0), "hourly": block("2026-12-21T01:00", None)}, 7200),
                         {1797804000: [1, 1, 36, 1, 1, 1], 1797807600: [1, 1, None, 1, 1, 1]})

    def month(self):
        self.keep("AAAA", world(1, True))
        return we.kept("AAAA", "UTC", NOW)

    def test_the_network_of_the_rain_has_to_prove_itself(self):
        days = [datetime(2026, 9, 1) + timedelta(days=d) for d in range(100)]
        wet = lambda t: t.toordinal() * 7 % 10 < 3  # noqa: E731
        times = [d + timedelta(hours=h) for d in days for h in range(24)]
        hourly = {"time": [t.strftime("%Y-%m-%dT%H:%M") for t in times], "probability": [60] * len(times),
                  **{f"precipitation_previous_day1_{m}": [0.02 if m != "gfs_seamless" else 0.2 if wet(t) else 0 for t in times] for m in we.LEARN_FROM}}  # only GFS knows it, by a little
        reports = {t.strftime("%Y-%m-%d %H:%M"): [10, "-RA" if wet(t) and t.hour == 5 else ""] for t in times}
        line = [0, 0, 0, 5, *[0] * 7]  # the amount of GFS
        school = lambda sign: {"rain": {"AAAA": {"mean": [0] * 11, "width": [1] * 11, "nets": [{"into": [[0] * 11], "shift": [0], "out": [0], "line": [sign * v for v in line], "start": 2.0}]}}}  # noqa: E731
        with unittest.mock.patch.object(ws, "read_school", lambda: school(1)):
            table = we.chance_lessons(hourly, reports, "UTC", "AAAA")
            self.assertTrue(table["net"])
            self.assertIsNone(we.chance_lessons(hourly, reports, "UTC", "BBBB")["net"])
        with unittest.mock.patch.object(ws, "read_school", lambda: school(-1)):
            self.assertIsNone(we.chance_lessons(hourly, reports, "UTC", "AAAA")["net"], "it is wrong")
        daily = [{"date": "2026-12-01", "precipitation_probability": 60, "precipitation": 0.5}]
        wx.rain_chances({"net": table["net"]}, [], daily, {"time": ["2026-12-01"], "precipitation_sum_ecmwf_ifs025": [0.5], "precipitation_sum_gfs_seamless": [4.8], "precipitation_sum_icon_seamless": [0.5]})
        self.assertEqual((daily[0]["chance"], daily[0]["chance_net"]), (80, 100), "the mean of 60 and of the network, which is sure")
        wx.rain_chances({"net": table["net"]}, [], daily, {})
        self.assertIsNone(daily[0]["chance"], "too few models")

    def test_without_the_file(self):
        ws.read_school.cache_clear()
        self.addCleanup(ws.read_school.cache_clear)
        with unittest.mock.patch.object(ws, "SCHOOL_FILE", "no-such-file.json"):
            self.assertIsNone(ws.taught("rain", "LCPH"))
        self.assertEqual(ws.with_school(None, 1.2, [], "2026-12-05"), 1.2)

    def test_what_has_been_taught(self):
        """The file itself: every network answers sensibly."""
        school = ws.read_school()
        self.assertTrue(len(school["temperature"]) >= 15 and len(school["rain"]) >= 14)
        for station, one in school["temperature"].items():
            self.assertLess(abs(ws.nets_say(one, one["mean"])), 1, station)
        for station, one in school["rain"].items():
            dry, wet = (ws.net_chance(one, [mm] * 6, "2027-01-15") for mm in (0, 10))
            self.assertTrue(wet > dry + 25 and (dry < 40 or station[0] == "U"), (station, dry, wet))  # single snowflakes: the engine leaves it out in such weather

    def test_more_is_fetched_to_what_is_kept(self):
        """tools/teach_school.py: reports are added to the end, only the last window of forecasts is taken anew, the third time nothing is asked."""
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))
        import teach_school as ts
        asked, day = [], ts.date
        folder, config, only = self.folder, os.path.join(self.folder, "c.txt"), os.path.join(self.folder, "only.txt")
        for path, text in ((config, json.dumps({"stations": [{"id": i, "latitude": 35.0, "longitude": 33.0} for i in ("LCPH", "LCLK")]})), (only, "LCPH\n")):
            with open(path, "w", encoding="utf-8") as f:
                f.write(text)

        def source(request, timeout):
            q = ts.urllib.parse.parse_qs(ts.urllib.parse.urlparse(request.full_url).query)
            asked.append((q["start_date"][0], q["end_date"][0], "models" in q) if "hourly" in q else tuple(int(q[k][0]) for k in ("month1", "day1", "month2", "day2")))
            text = json.dumps({"hourly": {"time": [q["end_date"][0] + "T23:00"]}}) if "hourly" in q else "station,valid,tmpc,wxcodes\nLCPH,2026-{:02}-{:02} 12:00,20,M\n".format(*asked[-1][2:])
            return contextlib.closing(unittest.mock.Mock(read=lambda: text.encode()))
        with unittest.mock.patch.object(ts.urllib.request, "urlopen", source), unittest.mock.patch.object(ts.time, "sleep"), contextlib.redirect_stdout(io.StringIO()):
            ts.fetch(folder, config, day(2026, 3, 1), day(2026, 6, 10), only)
            self.assertEqual(asked, [(2, 28, 6, 12), ("2026-03-01", "2026-05-30", True), ("2026-03-01", "2026-05-30", False), ("2026-05-31", "2026-06-10", True), ("2026-05-31", "2026-06-10", False)])
            asked.clear()
            ts.fetch(folder, config, day(2026, 3, 1), day(2026, 7, 1), only)
            self.assertEqual(asked, [(6, 13, 7, 3), ("2026-05-31", "2026-07-01", True), ("2026-05-31", "2026-07-01", False)])
            asked.clear()
            ts.fetch(folder, config, day(2026, 3, 1), day(2026, 7, 1), only)
            self.assertEqual(asked, [])
        with open(os.path.join(folder, "LCPH.csv"), encoding="utf-8") as f:
            self.assertEqual(f.read().count("\n"), 3)

    def test_nothing_to_learn_from(self):
        with contextlib.closing(we.open_db()) as db:
            self.assertEqual(we.night(db, [PLACE], NOW), 0)
            we.learn_radar(db, NOW)
        self.assertEqual(wx.TAUGHT.lessons("x"), wx.NOTHING_LEARNT)
        self.assertEqual(wx.TAUGHT.get("radar")["rule"], list(wx.RADAR_RULES[0]))
        self.assertEqual(we.study([]), {})


if __name__ == "__main__":
    unittest.main()
