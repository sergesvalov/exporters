"""The learning process: is a mistake that the models share found, checked on unseen days, used only when it helps, and applied by the exporter as it was learnt."""
import contextlib
import gzip
import json
import os
import random
import sys
import tempfile
import unittest
import unittest.mock
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import weather_exporter as wx  # noqa: E402
import weather_engine as we  # noqa: E402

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

    def test_nothing_to_learn_from(self):
        with contextlib.closing(we.open_db()) as db:
            self.assertEqual(we.night(db, [PLACE], NOW), 0)
            we.learn_radar(db, NOW)
        self.assertEqual(wx.TAUGHT.lessons("x"), wx.NOTHING_LEARNT)
        self.assertEqual(wx.TAUGHT.get("radar")["rule"], list(wx.RADAR_RULES[0]))
        self.assertEqual(we.study([]), {})


if __name__ == "__main__":
    unittest.main()
