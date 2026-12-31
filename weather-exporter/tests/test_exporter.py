import base64
import contextlib
import gzip
import json
import os
import random
import sys
import threading
import time
import tempfile
import types
import unittest
import zlib
import unittest.mock
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from io import BytesIO, StringIO
from zoneinfo import ZoneInfo

# The module reads its settings at import: start from a clean environment.
for _name in list(os.environ):
    if _name in ("CONFIG_FILE", "PORT", "LISTEN_ADDRESS", "LOCATION_NAME", "LATITUDE", "LONGITUDE", "TIMEZONE",
                 "METAR_STATION", "WMO_CITY_ID", "METEOALARM_COUNTRY", "METEOALARM_AREAS", "AIR_QUALITY") \
            or _name.endswith("_SECONDS"):
        os.environ.pop(_name, None)

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from parts import wx  # noqa: E402
import weather_engine as we  # noqa: E402

wx.GAPS, wx.GAP, wx.SPREAD = {}, 0, 0  # the tests of the pace set their own


def sample(name):
    with open(os.path.join(HERE, name), encoding="utf-8") as fh:
        return fh.read() if name.endswith((".xml", ".html")) else json.load(fh)


FORECAST, AIR, METAR, OFFICIAL = (sample("sample_forecast.json"), sample("sample_air_quality.json"),
                                  sample("sample_metar.json"), sample("sample_official.json"))
WARNINGS = sample("sample_warnings.xml")  # format of a real MeteoAlarm feed (entries from Greece)
NOW = 1796553000  # 2026-12-06 10:30 UTC, the time of the samples


def local(*args):
    """Unix time of a Cyprus local (UTC+2 in winter) date and time."""
    return datetime(*args, tzinfo=timezone(timedelta(hours=2))).timestamp()


def value(text, metric, **labels):
    """Value of the series `metric` that has all `labels` (other labels are ignored)."""
    for line in text.splitlines():
        if line.startswith(metric + "{") or line.startswith(metric + " "):
            if all(f'{k}="{v}"' in line for k, v in labels.items()):
                return float(line.rsplit(" ", 1)[1])
    raise AssertionError(f"{metric} {labels} not found in:\n{text}")


def render(build, data, **kwargs):
    m = wx.Metrics({"location": "Paphos"})
    build(m, data, **kwargs)
    return m.render()


class BuildTest(unittest.TestCase):
    def test_forecast(self):
        text = render(wx.build_forecast, FORECAST)
        self.assertEqual(value(text, "weather_temperature_celsius", source="model", location="Paphos"), 14.3)
        self.assertEqual(value(text, "weather_relative_humidity_ratio", source="model"), 0.82)
        self.assertEqual(value(text, "weather_wind_gust_meters_per_second", source="model"), 7.1)
        self.assertEqual(value(text, "weather_forecast_hourly_precipitation_probability_ratio", hours_ahead="0"), 1.0)
        self.assertEqual(value(text, "weather_forecast_daily_temperature_max_celsius", day="0"), 14.5)
        self.assertEqual(value(text, "weather_forecast_daily_precipitation_mm", day="0"), 4.0)
        self.assertEqual(value(text, "weather_sunrise_timestamp_seconds", day="0"), local(2026, 12, 6, 6, 43))
        self.assertEqual(text.count('hours_ahead="47"'), 4)

    def test_air_quality(self):
        text = render(wx.build_air_quality, AIR)
        self.assertEqual(value(text, "weather_air_quality_index", scale="european"), 27)
        self.assertEqual(value(text, "weather_air_pm2_5_micrograms_per_cubic_meter"), 3.1)

    def test_metar(self):
        text = render(wx.build_metar, METAR)
        self.assertEqual(value(text, "weather_temperature_celsius", source="station"), 14)
        self.assertAlmostEqual(value(text, "weather_wind_speed_meters_per_second", source="station"), 8 * wx.KNOT, places=4)
        self.assertEqual(value(text, "weather_visibility_meters", source="station"), 10000)
        self.assertEqual(value(text, "weather_cloud_ceiling_meters", source="station"), 1524)  # BKN050
        self.assertEqual(value(text, "weather_cloud_cover_ratio", source="station"), 0.875)
        self.assertAlmostEqual(value(text, "weather_relative_humidity_ratio", source="station"), 0.88, places=2)
        self.assertEqual(value(text, "weather_observation_timestamp_seconds", source="station"), NOW)
        self.assertIn('station="LCPH"', text)
        with self.assertRaises(ValueError):
            render(wx.build_metar, [])

    def test_metar_details(self):
        self.assertEqual(wx.metar_visibility({"rawOb": "METAR LCPH 061030Z 10008KT 4500 -RA BKN010"}), 4500)
        self.assertEqual(wx.metar_visibility({"rawOb": "METAR LCPH 061030Z 10008KT CAVOK 20/10 Q1012"}), 10000)
        self.assertEqual(wx.metar_visibility({"rawOb": "METAR KXYZ 061030Z 10008KT 3SM", "visib": "6+"}), 9656)
        text = render(wx.build_metar, [dict(METAR[0], wdir="VRB", wgst=20)])
        self.assertNotIn('weather_wind_direction_degrees{location="Paphos",source="station"}', text)
        self.assertAlmostEqual(value(text, "weather_wind_gust_meters_per_second", source="station"), 20 * wx.KNOT, places=4)

    def test_official(self):
        text = render(wx.build_official, OFFICIAL, now=NOW)
        self.assertEqual(value(text, "weather_official_forecast_temperature_max_celsius", day="0"), 17)
        self.assertEqual(value(text, "weather_official_forecast_info", day="1", weather="Light Snow"), 1)
        self.assertEqual(value(text, "weather_official_forecast_issued_timestamp_seconds"), local(2026, 12, 5, 16, 0))
        # a day later yesterday's forecast is skipped and the days shift
        text = render(wx.build_official, OFFICIAL, now=NOW + 86400)
        self.assertEqual(value(text, "weather_official_forecast_temperature_max_celsius", day="0"), 14)
        self.assertNotIn('date="2026-12-06"', text)

    def test_warnings(self):
        text = render(wx.build_warnings, WARNINGS, now=NOW)
        self.assertEqual(value(text, "weather_warning", area="Thessalia", level="yellow", type="rain"), 1)
        self.assertNotIn("West Makedonia", text, "expired at 06:00 UTC")
        self.assertEqual(value(text, "weather_warning_max_level"), 1)
        # before the onset: announced (0), max level 0; after the end: nothing but max level 0
        text = render(wx.build_warnings, WARNINGS, now=NOW - 86400)
        self.assertEqual(value(text, "weather_warning", area="West Makedonia", level="orange", type="low-temperature"), 0)
        self.assertEqual(value(text, "weather_warning_max_level"), 0)
        self.assertIn('area="East Sterea & Evvoia"', text, "double-escaped area names are unescaped")
        text = render(wx.build_warnings, WARNINGS, now=NOW + 2 * 86400)
        self.assertNotIn("weather_warning{", text)
        self.assertEqual(value(text, "weather_warning_max_level"), 0)

    def test_warning_level_fallback(self):
        self.assertEqual(wx.warning_level_type("Orange Wind Warning issued for Cyprus - Coast", ""), ("orange", "wind"))
        self.assertEqual(wx.warning_level_type("Something", "Severe"), ("orange", ""))


class PollerTest(unittest.TestCase):
    def make(self, fail=()):
        clock = [float(NOW)]
        calls = []

        def source(name, data, build):
            def fetch():
                calls.append(name)
                if name in fail:
                    raise ConnectionError(name + " down")
                return data
            return fetch, build

        poller = wx.Poller({
            "forecast": source("forecast", FORECAST, wx.build_forecast),
            "metar": source("metar", METAR, wx.build_metar),
        }, clock=lambda: clock[0])
        return poller, clock, calls

    def test_each_source_on_its_own_schedule(self):
        poller, clock, calls = self.make()
        poller.poll_due()
        self.assertEqual(calls, ["forecast", "metar"])
        clock[0] += 900  # forecast every 900 s, metar every 1200 s
        poller.poll_due()
        self.assertEqual(calls, ["forecast", "metar", "forecast"])
        text, ok = poller.metrics()
        self.assertTrue(ok)
        self.assertEqual(value(text, "weather_up"), 1)
        self.assertEqual(value(text, "weather_source_up", source="metar"), 1)
        self.assertEqual(value(text, "weather_temperature_celsius", source="station"), 14)
        types = [line.split()[2] for line in text.splitlines() if line.startswith("# TYPE")]
        self.assertEqual(len(types), len(set(types)), "HELP/TYPE once per metric")

    def test_failing_source_kept_then_dropped(self):
        poller, clock, calls = self.make()
        poller.poll_due()
        poller.sources[1].fetch = lambda: (_ for _ in ()).throw(ConnectionError("metar down"))
        clock[0] += 1200
        with redirect_stdout(StringIO()) as out:
            poller.poll_due()
        self.assertIn("metar down", out.getvalue())
        text = poller.metrics()[0]
        self.assertEqual(value(text, "weather_source_up", source="metar"), 0)
        self.assertEqual(value(text, "weather_source_errors_total", source="metar"), 1)
        self.assertIn('source="station"', text, "last good data is kept for a while")
        clock[0] += 3 * 1200
        text = poller.metrics()[0]
        self.assertNotIn('source="station"', text, "dropped after three intervals")

    def test_health_follows_forecast(self):
        poller, clock, _ = self.make(fail=("forecast",))
        with redirect_stdout(StringIO()):
            poller.poll_due()
        text, ok = poller.metrics()
        self.assertFalse(ok)
        self.assertEqual(value(text, "weather_up"), 0)
        self.assertEqual(value(text, "weather_source_up", source="metar"), 1)
        self.assertEqual(poller.sources[0].next_at, NOW + wx.RETRY_SECONDS)


class AirTest(unittest.TestCase):
    def test_daily_dust_and_pollen(self):
        data = dict(AIR, hourly={"time": ["2026-12-06T22:00", "2026-12-06T23:00", "2026-12-07T00:00"],
                                 "dust": [40, 310.5, 12], "european_aqi": [20, 80, None], "olive_pollen": [None, 7, None]})
        air = wx.json_air_quality(data)["air"]
        self.assertEqual([(d["date"], d["dust"], d["aqi"], d["pollen"]["olive"]) for d in air["days"]],
                         [("2026-12-06", 310.5, 80, 7), ("2026-12-07", 12, None, None)])
        self.assertEqual(wx.json_air_quality(AIR)["air"]["days"], [])
        self.assertIn("dust", wx.air_quality_url())


class ApiTest(unittest.TestCase):
    def make(self, **changes):
        clock = [float(NOW)]
        data = {"forecast": (FORECAST, wx.build_forecast), "air_quality": (AIR, wx.build_air_quality),
                "metar": (METAR, wx.build_metar), "official": (OFFICIAL, lambda m, d: wx.build_official(m, d, NOW)),
                "warnings": (WARNINGS, lambda m, d: wx.build_warnings(m, d, NOW))}
        data.update(changes)
        poller = wx.Poller({n: (lambda d=d: d, b) for n, (d, b) in data.items()}, clock=lambda: clock[0])
        return poller, clock

    def test_document(self):
        poller, _ = self.make()
        self.assertIsNone(poller.build_api(NOW), "nothing polled yet")
        poller.poll_due()
        doc = json.loads(poller.api())
        self.assertEqual((doc["current"]["temperature"], doc["current"]["humidity"], doc["current"]["code"]), (14.3, 82, 80))
        self.assertIsNone(doc["current"]["temperature_change_15m"], "no earlier value yet")
        self.assertEqual((len(doc["hourly"]), len(doc["daily"])), (48, 7))
        self.assertEqual(doc["hourly"][0]["time"], local(2026, 12, 6, 12, 0))
        self.assertEqual((doc["daily"][0]["date"], doc["daily"][0]["sunrise"]), ("2026-12-06", local(2026, 12, 6, 6, 43)))
        self.assertEqual((doc["air"]["aqi"], doc["air"]["pm2_5"]), (27, 3.1))
        self.assertEqual((doc["station"]["id"], doc["station"]["temperature"]), ("LCPH", 14))
        self.assertEqual(doc["official"]["days"][1]["weather"], "Light Snow")
        self.assertEqual(doc["official"]["days"][0]["temperature_max"], 17)
        self.assertIn(("Thessalia", "yellow", "rain"), [(w["area"], w["level"], w["type"]) for w in doc["warnings"]])

    def test_rain_by_the_quarter(self):
        block = {"time": ["2026-12-06T12:15", "2026-12-06T12:30"], "precipitation": [0.0, 0.4], "weather_code": [3, 61]}
        poller, _ = self.make(forecast=(dict(FORECAST, minutely_15=block), wx.build_forecast))
        poller.poll_due()
        minutes = json.loads(poller.api())["minutes"]
        self.assertEqual(minutes[1], {"time": local(2026, 12, 6, 12, 15), "precipitation": 0.4, "code": 61}, "the source stamps the end of a quarter")
        self.assertIn("forecast_minutely_15=16", wx.forecast_url())

    def test_sea(self):
        hourly = {"time": ["2026-12-06T12:00", "2026-12-06T13:00"], "wave_height": [0.6, None], "sea_surface_temperature": [18.7, 18.8]}
        poller, _ = self.make(marine=({"utc_offset_seconds": 7200, "hourly": hourly}, wx.no_metrics))
        poller.poll_due()
        self.assertEqual(json.loads(poller.api())["sea"], [{"time": local(2026, 12, 6, 12, 0), "wave": 0.6, "temperature": 18.7}])
        inland = dict(hourly, wave_height=[None, None])
        self.assertIsNone(wx.json_marine({"utc_offset_seconds": 7200, "hourly": inland})["sea"])
        self.assertIn("marine", wx.sources(dict(wx.HOME, sea=True)))
        behind = wx.place_info({"id": "x", "latitude": 35.2847, "longitude": 33.8903, "sea": True, "sea_point": [35.25, 34.08]})
        self.assertIn("latitude=35.25&longitude=34.08&", wx.marine_url(behind))
        self.assertIn("latitude=1.0&longitude=2.0&", wx.marine_url(wx.place_info({"id": "x", "latitude": 1, "longitude": 2, "sea": True})))
        self.assertTrue(wx.place_info({"id": "x", "latitude": 1, "longitude": 2, "sea": True})["sea"])

    def test_air_by_the_hour(self):
        hourly = {"time": ["2026-12-05T23:00", "2026-12-06T00:00", "2026-12-06T01:00"], "european_aqi": [20, 30, None], "dust": [1, 2, 3],
                  "olive_pollen": [9, 0, 4.5]}
        data = dict(AIR, utc_offset_seconds=7200, current=dict(AIR["current"], time="2026-12-06T12:00"), hourly=hourly)
        self.assertEqual(wx.json_air_quality(data)["air"]["hours"], [
            {"time": local(2026, 12, 6, 0, 0), "aqi": 30, "dust": 2, "pollen": {}},
            {"time": local(2026, 12, 6, 1, 0), "aqi": None, "dust": 3, "pollen": {"olive": 4.5}}], "from midnight, only pollen that is there")
        self.assertNotIn("hours", wx.json_part("air_global", data, NOW)["air_global"])

    def test_change_over_15_minutes(self):
        poller, clock = self.make()
        poller.poll_due()
        later = dict(FORECAST, current=dict(FORECAST["current"], time="2026-12-06T12:45", temperature_2m=13.8))
        poller.sources[0].fetch = lambda: later
        clock[0] += 900
        poller.poll_due()
        self.assertEqual(json.loads(poller.api())["current"]["temperature_change_15m"], -0.5)

    def test_missing_source_is_null_not_empty(self):
        poller, clock = self.make()
        poller.poll_due()
        poller.sources[4].success_at = NOW - 10 * 86400
        doc = json.loads(poller.build_api(NOW))
        self.assertIsNone(doc["warnings"])
        self.assertIsNotNone(doc["current"])
        clock[0] += 86400
        self.assertIsNone(poller.api(), "stale forecast: no document")

    def test_document_is_cached(self):
        poller, clock = self.make()
        poller.poll_due()
        with unittest.mock.patch.object(poller, "build_api", wraps=poller.build_api) as build:
            poller.api(), poller.api()
            self.assertEqual(build.call_count, 1)
            clock[0] += wx.API_CACHE_SECONDS
            poller.api()
            self.assertEqual(build.call_count, 2)


class PlacesTest(unittest.TestCase):
    CONFIGURED = [{"id": "paphos", "name": "Paphos town", "region": "South", "latitude": wx.LATITUDE, "longitude": wx.LONGITUDE},
                  {"id": "kyrenia", "name": "Kyrenia", "region": "North", "latitude": 35.3364, "longitude": 33.3192, "metar": "lcen"}]

    def make(self):
        clock, calls = [float(NOW)], []
        main = wx.Poller({"forecast": (lambda: FORECAST, wx.build_forecast),
                          "warnings": (lambda: WARNINGS, lambda m, d: wx.build_warnings(m, d, NOW))}, clock=lambda: clock[0])

        def make(place):
            other = dict(FORECAST, current=dict(FORECAST["current"], temperature_2m=9.5))
            return wx.Poller({"forecast": (lambda: calls.append(place["id"]) or other, wx.build_forecast)}, main.clock, place)
        main.poll_due()
        return wx.Places(main, self.CONFIGURED, make), clock, calls

    def test_place_is_fetched_on_demand_and_cached(self):
        places, clock, calls = self.make()
        self.assertEqual(calls, [])
        doc = json.loads(places.document("kyrenia"))
        self.assertEqual((doc["location"]["id"], doc["location"]["name"], doc["current"]["temperature"]), ("kyrenia", "Kyrenia", 9.5))
        self.assertTrue(doc["warnings"], "country warnings come from the main poller")
        places.document("kyrenia")
        self.assertEqual(calls, ["kyrenia"])
        clock[0] += 900
        places.document("kyrenia")
        self.assertEqual(calls, ["kyrenia"] * 2)

    def test_every_place_gets_warnings_of_both_services(self):
        north = {"service": "kktc", "text": "Fırtına"}
        answer = [lambda: [north]]
        clock = [float(NOW)]
        main = wx.Poller({"forecast": (lambda: FORECAST, wx.build_forecast),
                          "warnings": (lambda: WARNINGS, lambda m, d: wx.build_warnings(m, d, NOW))}, clock=lambda: clock[0])
        main.poll_due()
        configured = [self.CONFIGURED[0], dict(self.CONFIGURED[1], kktc_station="Girne")]
        places = wx.Places(main, configured, lambda p: wx.Poller({"forecast": (lambda: FORECAST, wx.build_forecast)}, main.clock, p),
                           lambda now: wx.Poller({"kktc_warnings": (lambda: answer[0](), wx.no_metrics)}, now))
        for place_id in ("paphos", "kyrenia"):
            doc = json.loads(places.document(place_id))
            self.assertEqual({w["service"] for w in doc["warnings"]}, {"meteoalarm", "kktc"}, place_id)
            self.assertEqual(doc["warning_sources"], {"meteoalarm": True, "kktc": True})
        clock[0] += 86400   # the feeds went silent: unknown, not "no warnings"
        answer[0] = lambda: 1 / 0
        doc = json.loads(places.document("paphos")) if places.main.api() else {"warnings": None, "warning_sources": {}}
        self.assertIsNone(doc["warnings"])

    def test_two_first_readers_both_get_the_forecast(self):
        places, _, calls = self.make()
        slow = lambda: time.sleep(0.2) or calls.append("slow") or FORECAST
        places.pollers["kyrenia"] = wx.Poller({"forecast": (slow, wx.build_forecast)}, places.main.clock, places.pollers["kyrenia"].place)
        got = []
        readers = [threading.Thread(target=lambda: got.append(places.document("kyrenia"))) for _ in range(3)]
        for r in readers:
            r.start()
        for r in readers:
            r.join()
        self.assertEqual((len(got), None in got, calls), (3, False, ["slow"]))

    def test_main_place_and_listing(self):
        places, _, calls = self.make()
        for place_id in ("", "paphos"):
            doc = json.loads(places.document(place_id))
            self.assertEqual((doc["location"]["id"], doc["current"]["temperature"]), ("paphos", 14.3))
        self.assertEqual([(p["id"], p["region"]) for p in doc["places"]], [("paphos", "South"), ("kyrenia", "North")])
        self.assertEqual(calls, [])
        self.assertFalse(places.known("moscow"))

    def test_history(self):
        places, clock, _ = self.make()
        clock[0] = float(NOW)
        times = [time.strftime("%Y-%m-%dT%H:00", time.gmtime(NOW + 7200 + 3600 * h)) for h in range(-30, 5)]
        weather = {"utc_offset_seconds": 7200, "hourly": {"time": times, "temperature_2m": list(range(35)), "precipitation": [0.1] * 35}}
        air = {"utc_offset_seconds": 7200, "hourly": {"time": times[2:], "dust": [40] * 33, "european_aqi": [20] * 33}}
        answers = [(weather, air), (weather, None)]
        places.fetch_past = lambda place: answers.pop(0)
        hours = json.loads(places.history("kyrenia"))["hours"]
        self.assertTrue(all(h["time"] <= NOW for h in hours), "only hours that have begun")
        self.assertGreater(hours[-1]["time"], NOW - 3600)
        self.assertEqual((hours[0]["date"], hours[0]["temperature"], hours[0]["dust"], hours[0]["humidity"]), (times[0][:10], 0, None, None))
        self.assertEqual((hours[2]["dust"], hours[2]["aqi"]), (40, 20))
        places.history("kyrenia")
        self.assertEqual(len(answers), 1, "cached")
        clock[0] += wx.HISTORY_CACHE_SECONDS
        self.assertIsNone(json.loads(places.history("kyrenia"))["hours"][5]["dust"], "no air quality: the weather is still there")
        self.assertIsNone(places.history("paphos"), "the source does not answer")

    def test_sources_of_a_place(self):
        place = wx.place_info(self.CONFIGURED[1])
        self.assertEqual(set(wx.sources(place, warnings=False)), {"forecast", "models", "ensemble", "air_quality", "air_global", "air_silam", "metar"})
        self.assertIn("latitude=35.3364", wx.forecast_url(place))
        self.assertEqual(place["metar"], "LCEN")


class KktcTest(unittest.TestCase):
    def test_station(self):
        s = wx.read_kktc_station(sample("sample_kktc_stations.html"), "Girne")
        self.assertEqual((s["temperature"], s["pressure"], s["wind_direction"], s["visibility"]), (19.2, 1015.9, 60, 10000))
        self.assertAlmostEqual(s["wind_speed"], 12 * wx.KNOT, places=4)
        self.assertEqual(s["time"], datetime(2026, 12, 25, 9, 0, tzinfo=timezone.utc).timestamp())
        with self.assertRaises(ValueError):
            wx.read_kktc_station(sample("sample_kktc_stations.html"), "Atlantis")

    def test_forecast(self):
        page = sample("sample_kktc_forecast.html")
        days = wx.read_kktc_forecast(page, "Girne")["days"]
        self.assertEqual(days[0], {"date": "2026-12-26", "weather": "Rain", "temperature_min": 16, "temperature_max": 20})
        self.assertEqual([d["weather"] for d in days[1:]], ["Thunderstorms"] * 2)
        for town in ("Lefke", "Güzelyurt", "Yenierenköy", "İskele"):
            self.assertEqual(len(wx.read_kktc_forecast(page, town)["days"]), 3, town)

    def test_warnings(self):
        page = """<marquee><p> <a href="x"> Taurus'ta F&#305;rtına Beklenmektedir !!!</a> &nbsp; <a href="#"> </a></p></marquee>"""
        self.assertEqual([w["text"] for w in wx.read_kktc_warnings(page)], ["Taurus'ta Fırtına Beklenmektedir !!!"])
        self.assertEqual(wx.read_kktc_warnings("<html></html>"), [])

    def test_page_is_shared_by_places(self):
        calls, pages = [], wx.SharedPage(wx.KKTC_URL + "x", 100)
        with unittest.mock.patch.object(wx, "http_get", lambda url, accept, encoding: calls.append(url) or "page"):
            pages.get(), pages.get()
        self.assertEqual(calls, ["http://kktcmeteor.org/x"])


class AirStationTest(unittest.TestCase):
    PAGE = sample("sample_air_stations.html")

    def test_station(self):
        s = wx.read_air_station(self.PAGE, "Paphos - Traffic Station")
        self.assertEqual((s["pm10"], s["pm2_5"], s["ozone"], s["nitrogen_dioxide"], s["sulphur_dioxide"]), (55.6, 28.4, 96.5, 8.7, 0.7))
        self.assertEqual(s["time"], datetime(2026, 12, 25, 12, tzinfo=timezone.utc).timestamp())
        self.assertEqual(s["aqi"], 48)
        gas_only = wx.read_air_station(self.PAGE, "Ormidia Industrial Station")
        self.assertEqual((gas_only["pm10"], gas_only["ozone"], gas_only["aqi"]), (None, 73.4, None))
        with self.assertRaises(ValueError):
            wx.read_air_station(self.PAGE, "Atlantis")

    def test_global_model_has_the_same_shape(self):
        data = dict(AIR, hourly={"time": ["2026-12-06T00:00", "2026-12-06T01:00"], "dust": [5, 40], "european_aqi": [20, 30], "olive_pollen": [1, 2]})
        europe, world = (wx.json_part(n, data, NOW)[k] for n, k in (("air_quality", "air"), ("air_global", "air_global")))
        self.assertEqual((world["aqi"], world["days"][0]["dust"]), (europe["aqi"], 40))
        self.assertTrue("pollen" in europe and "pollen" not in world and "pollen" not in world["days"][0])
        self.assertIn("domains=cams_global", wx.air_quality_url(model="cams_global"))

    def test_index_bands(self):
        for value, aqi in ((0, 0), (5, 20), (15, 40), (50, 60), (90, 80), (140, 100), (190, 120)):
            self.assertEqual(wx.european_aqi({"pm2_5": value}), aqi)
        self.assertEqual(wx.european_aqi({"pm2_5": 5, "pm10": 737}), round(100 + 20 * (737 - 195 - 75) / 75))

    def test_summer_time(self):
        for text, utc_hour in (("29/03/2026 02:00", 0), ("29/03/2026 04:00", 1), ("01/07/2026 14:00", 11), ("25/10/2026 05:00", 3)):
            self.assertEqual(datetime.fromtimestamp(wx.cyprus_time(text), timezone.utc).hour, utc_hour, text)

    def test_silent_station_is_null(self):
        data = {"time": NOW - 3600}
        self.assertEqual(wx.json_part("air_station", data, NOW), {"air_station": data})
        self.assertEqual(wx.json_part("air_station", data, NOW + 3 * 3600), {"air_station": None})


class TranslatorTest(unittest.TestCase):
    def test_cypriot_towns_get_their_usual_names(self):
        text = "Girne'de ve İskele, GaziMağusa bölgelerinde fırtına"
        self.assertEqual(wx.usual_towns(text, "en"), "Kyrenia'de ve Trikomo, Famagusta bölgelerinde fırtına")
        self.assertEqual(wx.usual_towns(text, "ru"), "Kyrenia'de ve İskele, Famagusta bölgelerinde fırtına")
        asked = []
        wx.Translator(lambda q, s, t: asked.append(q) or "storm")("Girne", "tr", "en")
        self.assertEqual(asked, ["Kyrenia"])

    def test_every_text_is_asked_once(self):
        asked, clock = [], [0.0]

        def fetch(text, source, target):
            asked.append((text, target))
            if text == "bad":
                raise OSError("no network")
            return "same" if text == "odd" else {"ru": "Ожидается &quot;шторм&quot;", "en": "Storm expected", "el": "Αναμένεται καταιγίδα"}[target]
        tr = wx.Translator(fetch, lambda: clock[0])
        self.assertEqual([tr(x, "tr", "ru") for x in ("fırtına", "fırtına", "bad", "bad", "odd")], ['Ожидается "шторм"'] * 2 + [None] * 3)
        self.assertEqual(asked, [("fırtına", "ru"), ("bad", "ru"), ("odd", "ru")])
        clock[0] = 3600
        tr("bad", "tr", "ru")
        self.assertEqual(asked[-1], ("bad", "ru"))
        self.assertEqual(wx.translated([{"text": "fırtına"}], "tr", tr),
                         [{"text": "fırtına", "text_ru": 'Ожидается "шторм"', "text_en": "Storm expected", "text_el": "Αναμένεται καταιγίδα"}])
        self.assertEqual(sorted(wx.translated([{"text": "шторм"}], "ru", tr)[0]), ["text", "text_el", "text_en"])
        self.assertIsNone(wx.translated([{"text": ""}], "ru", tr)[0]["text_en"])


class DustTest(unittest.TestCase):
    def test_waves(self):
        def run(*values):
            return wx.waves([(i * 3600, v) for i, v in enumerate(values)], 150)
        self.assertEqual(run(10, 200, 400, 20, 160, 10, 10), [{"start": 3600, "end": 5 * 3600, "peak": 400}])
        self.assertEqual(run(200, 10, 10, 10), [{"start": None, "end": 3600, "peak": 200}])
        self.assertEqual(run(10, 200, 10), [{"start": 3600, "end": None, "peak": 200}])  # an hour is not an end yet
        self.assertEqual(run(10, None, 20), [])

    def test_station_log(self):
        log = wx.StationLog()
        for hour, pm10 in ((0, 50), (1, 300), (1, 300), (2, None), (3, 60), (4, 50)):
            got = log.add({"id": "Paphos", "time": hour * 3600.0, "pm10": pm10})
        self.assertEqual(got["dust_waves"], [{"start": 3600, "end": 7200, "peak": 300}])
        self.assertEqual(log.add({"id": "Paphos", "time": 90 * 3600.0, "pm10": 5})["dust_waves"], [])


class StationReadingTest(unittest.TestCase):
    def test_all_stations_are_logged(self):
        page = sample("sample_air_stations.html")
        page += page.replace("Paphos - Traffic Station", "Nicosia - Traffic Station")
        old = wx.PLACES
        wx.PLACES = [{"air_station": "Nicosia - Traffic Station"}, {"air_station": "No such"}, {}]
        try:
            self.assertEqual(wx.station_reading("Paphos - Traffic Station", page)["id"], "Paphos - Traffic Station")
            self.assertIn("Nicosia - Traffic Station", wx.STATION_LOG.hours)
            with self.assertRaises(ValueError):
                wx.station_reading("No such", page)
        finally:
            wx.PLACES = old


class RussiaTest(unittest.TestCase):
    FEED = """<feed xmlns="http://www.w3.org/2005/Atom">
      <entry><id>https://meteoinfo.ru/a.xml</id><summary type="text">Москва: Туман (уровень опасности 2 из 3)</summary></entry>
      <entry><id>https://meteoinfo.ru/b.xml</id><summary type="text">Московская обл.: Туман (уровень опасности 1 из 3)</summary></entry>
      <entry><id>https://elsewhere.example/c.xml</id><summary type="text">Москва: Ветер (уровень опасности 3 из 3)</summary></entry></feed>"""
    CAP = """<alert xmlns="urn:oasis:names:tc:emergency:cap:1.2"><status>Actual</status><msgType>Alert</msgType><info><event>Туман</event>
      <onset>2026-12-06T09:00:00-00:00</onset><expires>2026-12-06T18:00:00-00:00</expires><description>Видимость 500 м.</description>
      <area><areaDesc>Москва</areaDesc></area></info></alert>"""

    def test_warnings(self):
        self.assertEqual(wx.roshydromet_links(self.FEED, "Москва"), [("https://meteoinfo.ru/a.xml", "orange")])
        w = wx.read_roshydromet(self.CAP, "orange")
        self.assertEqual((w["service"], w["area"], w["level"], w["type"], w["text"]), ("roshydromet", "Москва", "orange", "туман", "Видимость 500 м."))
        self.assertEqual(w["expires"] - w["onset"], 9 * 3600)
        self.assertIsNone(wx.read_roshydromet(self.CAP.replace(">Alert<", ">Cancel<"), "red"))

    def test_moscow_has_its_own_warnings_and_time_zone(self):
        clock = [float(NOW)]
        moscow = {"id": "ru-moscow", "name": "Москва", "region": "Россия", "latitude": 55.7558, "longitude": 37.6173,
                  "timezone": "Europe/Moscow", "roshydromet_area": "Москва", "air_station": ""}
        self.assertIn("timezone=Europe%2FMoscow", wx.forecast_url(wx.place_info(moscow)))
        self.assertIn("timezone=Europe%2FMoscow", wx.history_url(wx.FORECAST_URL, wx.HISTORY, wx.place_info(moscow)))
        main = wx.Poller({"forecast": (lambda: FORECAST, wx.build_forecast),
                          "warnings": (lambda: WARNINGS, lambda m, d: wx.build_warnings(m, d, NOW))}, clock=lambda: clock[0])
        main.poll_due()
        fog = wx.read_roshydromet(self.CAP, "orange")
        places = wx.Places(main, [moscow], lambda p: wx.Poller(
            {"forecast": (lambda: FORECAST, wx.build_forecast), "roshydromet": (lambda: [fog], wx.no_metrics)}, main.clock, p))
        doc = json.loads(places.document("ru-moscow"))
        self.assertEqual((doc["warnings"], doc["warning_sources"], doc["location"]["timezone"]), ([fog], {"roshydromet": True}, "Europe/Moscow"))

    def test_prolonged_warnings(self):
        def w(onset, expires, text="ice"):
            return {"area": "Tomsk", "level": "yellow", "type": "other", "onset": onset, "expires": expires, "text": text}
        self.assertEqual(wx.prolonged([w(5, 20), w(1, 10), w(10, 12, "drifts"), w(20, 30), w(40, 50)]),
                         [w(1, 30), w(10, 12, "drifts"), w(40, 50)])
        self.assertEqual(wx.prolonged([w(1, None), w(5, 9)]), [w(1, None)])

    def test_georgian_station_and_no_foreign_warnings(self):
        now = datetime(2026, 12, 26, 7, 7, tzinfo=timezone.utc).timestamp()  # 11:07 in Tbilisi

        def rows(name, first, last, value):
            return {"substance": {"name": name}, "data1hour_set": [
                {"date_time": f"2026-12-26T{h:02d}:00:00", "value": value + h} for h in range(first, last + 1)]}
        stations = [{"code": "KZBG", "stationequipment_set": [
            rows("PM2.5", 0, 17, 20), rows("PM10", 0, 17, 40), rows("NO2", 0, 11, 10), rows("O3", 0, 13, 5), rows("CO", 0, 13, 0)]}]
        got = wx.read_georgia_air(stations, "KZBG", "Tbilisi - Kazbegi Avenue")
        self.assertEqual(got["time"], now - 7 * 60, "the last measured hour, not the last listed one")
        self.assertEqual((got["pm2_5"], got["pm10"], got["nitrogen_dioxide"], got["ozone"], got["sulphur_dioxide"]), (31, 51, 21, 16, None))
        self.assertTrue(got["daily_mean"] and got["aqi"] and got["id"].startswith("Tbilisi"))
        self.assertIsNone(wx.json_part("air_station", got, now + 4 * 3600)["air_station"], "a silent station is not shown")
        for bad in ([], [{"code": "KZBG", "stationequipment_set": [rows("PM10", 1, 0, 0)]}]):
            with self.assertRaises(ValueError):
                wx.read_georgia_air(bad, "KZBG", "x")
        url = wx.georgia_air_url("KZBG", now)
        self.assertIn("from_date_time=2026-12-25T23%3A00%3A00&to_date_time=2026-12-26T19%3A00%3A00&station_code=KZBG", url)
        place = wx.place_info({"id": "ge-tbilisi", "latitude": 41.7225, "longitude": 44.7925, "timezone": "Asia/Tbilisi",
                               "georgia_station": "KZBG", "air_station": "Tbilisi - Kazbegi Avenue", "warnings": "off"})
        self.assertFalse(place["warnings"])
        self.assertTrue(wx.place_info({"id": "x", "latitude": 1, "longitude": 1})["warnings"])
        self.assertTrue({"air_station", "air_silam", "air_global"} <= wx.sources(place, warnings=False).keys())

    def test_armenian_sensors_and_stale_forecast(self):
        region = {"slug": "yerevan", "measurement_time": "2026-12-26T20:16:09+04:00", "pm2.5": 118.9, "pm10": 193.5, "no2": None, "station_count": 151}
        got = wx.read_armenia_air(region, "Yerevan")
        self.assertEqual((got["id"], got["pm2_5"], got["ozone"], got["network"], got["dust_waves"]), ("Yerevan", 118.9, None, True, []))
        self.assertEqual(got["time"], datetime(2026, 12, 26, 16, 16, 9, tzinfo=timezone.utc).timestamp())
        self.assertGreater(got["aqi"], 80)
        for bad in ({"station_count": 3}, {"pm10": None}, {"measurement_time": None}):
            with self.assertRaises(ValueError):
                wx.read_armenia_air({**region, **bad}, "Yerevan")
        raw = {"id": "am-yerevan", "latitude": 40.1777, "longitude": 44.5126, "timezone": "Asia/Yerevan", "wmo_city": "66", "armenia_city": "yerevan",
               "air_station": "Yerevan", "warnings": "off"}
        self.assertTrue({"official", "air_station", "air_silam", "air_global"} <= wx.sources(wx.place_info(raw), warnings=False).keys())
        issued = datetime(2026, 12, 21, 8, tzinfo=timezone.utc).timestamp()  # noon in Yerevan
        answer = {"city": {"timeZone": "+0400", "forecast": {"issueDate": "2026-12-21 12:00:00", "forecastDay": [
            {"forecastDate": "2026-12-23", "weather": "Cloudy", "minTemp": "-4", "maxTemp": "3"}]}}}
        self.assertEqual(wx.json_official(answer, issued + 86400)["official"]["days"][0]["temperature_max"], 3)
        self.assertIsNone(wx.json_official(answer, issued + 49 * 3600)["official"], "nobody updates it")
        answer["city"]["forecast"]["issueDate"] = ""
        self.assertIsNone(wx.json_official(answer, issued + 7 * 86400)["official"], "all its days have passed")
        answer["city"]["forecast"]["issueDate"] = "2026-12-21 12:00:00"
        now = [issued + 3600]
        main = wx.Poller({"forecast": (lambda: FORECAST, wx.build_forecast)}, lambda: now[0])
        places = wx.Places(main, [raw], lambda p: wx.Poller({"forecast": (lambda: FORECAST, wx.build_forecast), "official": (lambda: answer, wx.no_metrics)}, main.clock, p))
        doc = json.loads(places.document("am-yerevan"))
        self.assertEqual((doc["official"]["service"], doc["warnings"], doc["warning_sources"]), ("armenia", None, {}))

    def test_place_outside_the_european_grids(self):
        raw = {"id": "ru-tomsk", "latitude": 56.484, "longitude": 84.948, "timezone": "Asia/Tomsk"}
        place = wx.place_info(raw)
        self.assertEqual(set(wx.sources(place, warnings=False)), {"forecast", "models", "ensemble", "air_quality", "air_silam"})
        url = wx.silam_url(place, NOW)
        self.assertTrue(url.startswith(wx.SILAM_GLOBAL_URL) and "var=vmr_O3_gas" in url and "vertCoord" not in url, url)
        row = wx.read_silam('time,cnc_PM2_5[unit="kg/m3"],cnc_PM10[unit="kg/m3"],vmr_dust[unit="kg/mole"],vmr_NO2_gas[unit="mole/mole"],vmr_O3_gas[unit="mole/mole"]\n'
                            "2026-12-25T05:00:00Z,9.5E-9,1.2E-8,1.0E-9,5.0E-9,1.8E-8\n")[0][1]
        self.assertEqual({k: round(v, 1) for k, v in row.items()}, {"pm2_5": 9.5, "pm10": 12.0, "dust": 12.0, "nitrogen_dioxide": 9.6, "ozone": 35.9})
        poller = wx.Poller({"forecast": (lambda: FORECAST, wx.build_forecast), "air_silam": (lambda: None, wx.no_metrics)}, lambda: float(NOW), place)
        poller.poll(poller.sources[0])
        loading = json.loads(poller.build_api(float(NOW)))
        self.assertEqual(loading["sources"]["air_silam"], {"ok": True, "updated": None}, "not asked yet is not broken")
        listing = {p["id"]: p["air_models"] for p in wx.Places(wx.Poller({}, lambda: 0.0, wx.HOME), [raw]).listing}
        self.assertTrue(all(p["timezone"] for p in wx.Places(wx.Poller({}, lambda: 0.0, wx.HOME), [raw]).listing), "clocks of another city")
        self.assertEqual(listing["ru-tomsk"], ["silam", "global"])

    def test_silam(self):
        names = list(wx.SILAM)
        head = "time,station,latitude[unit=\"degrees_north\"]," + ",".join(f'{n}[unit="x"]' for n in names)
        rows = [f"2026-12-06T{h:02}:00:00Z,x,55.7," + ",".join("-9.9999898E14" if n == "cnc_SO2_gas" else "1.0E-6" if "gas" in n else "3.0E-8"
                                                               for n in names) for h in range(24)]
        hours = wx.read_silam("\n".join([head, *rows]))
        self.assertEqual(len(hours), 24)
        air = wx.json_silam(hours, hours[12][0] + 60, 3 * 3600)
        self.assertEqual((air["pm2_5"], air["dust"], air["nitrogen_dioxide"], air["ozone"], air["aqi"]), (30.0, 90.0, 46.0, 48.0, 52))
        self.assertNotIn("sulphur_dioxide", air)
        self.assertEqual([d["date"] for d in air["days"]], ["2026-12-06", "2026-12-07"])  # Moscow is three hours ahead
        with self.assertRaises(ValueError):
            wx.json_silam(hours, hours[-1][0] + 9000, 0)
        self.assertIn("var=cnc_PM2_5&var=cnc_PM10", wx.silam_url(wx.HOME, NOW))
        with self.assertRaises(ValueError):
            wx.read_silam("<html>")

    def test_pollen_mean_needs_a_whole_day(self):
        hourly = {"time": [f"2026-04-01T{h:02}:00" for h in range(24)] + ["2026-04-02T00:00"], "birch_pollen": [0, 100] * 12 + [500]}
        self.assertEqual(wx.daily_mean(hourly, "birch_pollen"), {"2026-04-01": 50.0})


class IsraelTest(unittest.TestCase):
    DAILY = """<?xml version="1.0" encoding="ISO-8859-8"?><F><Identification><IssueDateTime>2026-12-26 17:24</IssueDateTime></Identification>
      <Location><LocationMetaData><LocationNameEng>Haifa</LocationNameEng></LocationMetaData><LocationData>
      <TimeUnitData><Date>2026-12-26</Date><Element><ElementName>Minimum temperature</ElementName><ElementValue>14</ElementValue></Element></TimeUnitData>
      <TimeUnitData><Date>2026-12-27</Date><Element><ElementName>Maximum temperature</ElementName><ElementValue>20</ElementValue></Element>
      <Element><ElementName>Minimum temperature</ElementName><ElementValue>12</ElementValue></Element>
      <Element><ElementName>Weather code</ElementName><ElementValue>1220</ElementValue></Element></TimeUnitData></LocationData></Location></F>"""
    AREAS = ["zevulun valley", "carmel mt."]

    @staticmethod
    def hours(rows):
        return "<F><Location><LocationMetaData><LocationNameEng>Arad </LocationNameEng></LocationMetaData>" + "".join(
            f"<Forecast><ForecastTime>{at}</ForecastTime><Temperature>{t}</Temperature><WeatherCode>{code}</WeatherCode></Forecast>"
            for at, t, code in rows) + "</Location></F>"

    @staticmethod
    def feed(*areas, onset="2026-12-06T09:00:00+00:00", expires="2026-12-06T18:00:00+00:00"):
        return "".join(f"""<entry><title>Orange Fog Warning issued for Israel - {a}</title><cap:areaDesc>{a}</cap:areaDesc>
          <cap:onset>{onset}</cap:onset><cap:expires>{expires}</cap:expires></entry>""" for a in areas)

    @staticmethod
    def atom(entries):
        return f'<feed xmlns="http://www.w3.org/2005/Atom" xmlns:cap="urn:oasis:names:tc:emergency:cap:1.2">{entries}</feed>'

    def test_daily_forecast(self):
        got = wx.read_ims_daily(self.DAILY, "Haifa")
        self.assertEqual((got["service"], got["issued"]), ("ims", "2026-12-26 17:24"))
        self.assertEqual(got["days"], [{"date": "2026-12-26", "weather": "", "temperature_min": 14, "temperature_max": None},
                                       {"date": "2026-12-27", "weather": "Partly Cloudy", "temperature_min": 12, "temperature_max": 20}])
        self.assertIsNone(wx.read_ims_daily(self.DAILY, "Arad"))
        self.assertEqual(wx.json_part("official", got, NOW), {"official": got})

    def test_small_town_has_four_hours_a_day(self):
        rows = [(f"2026-12-28 {h}:00:00", t, c) for h, t, c in (("02", 9.5, 1230), ("08", 9, 1140), ("14", 15.2, 1250), ("20", 11, 1250))]
        day = {"date": "2026-12-28", "weather": "Rain", "temperature_min": 9, "temperature_max": 15.2}
        self.assertEqual(wx.read_ims_hours(self.hours([*rows, ("2026-12-29 02:00:00", 5, 1250)]), "Arad")["days"], [day], "a cut day is no day")
        rows[1] = ("2026-12-28 08:00:00", 9, 1230)
        self.assertEqual(wx.read_ims_hours(self.hours(rows), "Arad")["days"][0]["weather"], "Clear", "the sky of the afternoon")
        with self.assertRaises(ValueError):
            wx.read_ims_hours(self.hours(rows), "Eilat")

    def test_warnings_of_the_own_areas_once(self):
        now = datetime(2026, 12, 6, 8, tzinfo=timezone.utc).timestamp()
        got = wx.ims_warnings(self.atom(self.feed("Zevulun Valley", "Carmel Mt.", "Gush Dan")), self.AREAS, now)
        self.assertEqual([(w["service"], w["area"], w["level"], w["type"]) for w in got], [("ims", "Zevulun Valley, Carmel Mt.", "orange", "fog")])
        later = self.feed("Zevulun Valley", "Carmel Mt.", onset="2026-12-06T15:00:00+00:00", expires="2026-12-06T21:00:00+00:00")
        got = wx.ims_warnings(self.atom(self.feed("Zevulun Valley", "Carmel Mt.") + later), self.AREAS, now)
        self.assertEqual([w["expires"] - w["onset"] for w in got], [12 * 3600], "a renewed warning is the same one")
        self.assertEqual(wx.ims_warnings(self.atom(self.feed("Gush Dan")), self.AREAS, now), [])

    def test_document_has_no_cypriot_warnings(self):
        main = wx.Poller({"forecast": (lambda: FORECAST, wx.build_forecast),
                          "warnings": (lambda: WARNINGS, lambda m, d: wx.build_warnings(m, d, NOW))}, clock=lambda: float(NOW))
        main.poll_due()
        haifa = {"id": "il-haifa", "name": "Хайфа", "region": "Израиль", "latitude": 32.8191, "longitude": 34.9983,
                 "timezone": "Asia/Jerusalem", "ims_city": "Haifa", "ims_areas": ["Zevulun Valley"]}
        self.assertTrue({"official", "ims"} <= wx.sources(wx.place_info(haifa), warnings=False).keys())
        places = wx.Places(main, [haifa], lambda p: wx.Poller(
            {"forecast": (lambda: FORECAST, wx.build_forecast), "ims": (lambda: [], wx.no_metrics),
             "official": (lambda: wx.read_ims_daily(self.DAILY, "Haifa"), wx.no_metrics)}, main.clock, p))
        doc = json.loads(places.document("il-haifa"))
        self.assertEqual((doc["warnings"], doc["warning_sources"], doc["official"]["service"]), ([], {"ims": True}, "ims"))


class HttpTest(unittest.TestCase):
    def test_metrics_and_health_endpoints(self):
        poller = wx.Poller({"forecast": (lambda: FORECAST, wx.build_forecast)}, clock=lambda: NOW)
        server = ThreadingHTTPServer(("127.0.0.1", 0), wx.make_handler(poller))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            with self.assertRaises(urllib.error.HTTPError) as err:
                urllib.request.urlopen(base + "/health", timeout=5)
            self.assertEqual(err.exception.code, 503)
            with self.assertRaises(urllib.error.HTTPError) as err:
                urllib.request.urlopen(base + "/api/weather", timeout=5)
            self.assertEqual(err.exception.code, 503)
            poller.poll_due()
            with urllib.request.urlopen(base + "/api/weather", timeout=5) as resp:
                self.assertEqual(json.load(resp)["location"]["name"], "Paphos")
            with self.assertRaises(urllib.error.HTTPError) as err:
                urllib.request.urlopen(base + "/api/weather?place=nowhere", timeout=5)
            self.assertEqual(err.exception.code, 404)
            with urllib.request.urlopen(base + "/health", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
            with urllib.request.urlopen(base + "/metrics", timeout=5) as resp:
                self.assertIn("weather_temperature_celsius", resp.read().decode())
        finally:
            server.shutdown()
            server.server_close()

    def test_silence_of_the_sources_of_every_place(self):
        now, broken = [float(NOW)], []

        def official():
            if broken:
                raise OSError("no answer")
            return wx.read_ims_daily(IsraelTest.DAILY, "Haifa")
        main = wx.Poller({"forecast": (lambda: FORECAST, wx.build_forecast)}, lambda: now[0])
        haifa = {"id": "il-haifa", "name": "Haifa", "region": "Israel", "latitude": 32.8, "longitude": 35.0, "timezone": "Asia/Jerusalem"}
        never = {"dead": (lambda: 1 / 0, wx.no_metrics)}
        places = wx.Places(main, [haifa], lambda p: wx.Poller({"forecast": (lambda: FORECAST, wx.build_forecast), "official": (official, wx.no_metrics), **never}, main.clock, p))
        self.assertEqual(places.silence(), "", "nobody has asked yet")
        places.document("il-haifa")
        self.assertEqual(json.loads(places.document("il-haifa"))["utc_offset_seconds"], FORECAST["utc_offset_seconds"])
        broken.append(1)
        now[0] += 7200
        places.document("il-haifa")
        text = places.silence()
        for source, seconds in (("forecast", 0), ("official", 0), ("dead", 7200)):
            self.assertIn(f'weather_place_source_silent_seconds{{country="il",place="il-haifa",source="{source}"}} {seconds}\n', text)
        now[0] += 3600
        self.assertIn('source="official"} 3600\n', places.silence(), "since the first failure")

    def test_answers_may_be_packed(self):
        text = "\u05d7\u05d9\u05e4\u05d4"
        for packed in (False, True):
            body = text.encode("iso-8859-8")
            answer = unittest.mock.MagicMock(headers={"Content-Encoding": "gzip"} if packed else {})
            answer.__enter__.return_value = answer
            answer.read.return_value = gzip.compress(body) if packed else body
            with unittest.mock.patch.object(wx.urllib.request, "urlopen", return_value=answer):
                self.assertEqual(wx.http_get("https://example.org/", encoding="iso-8859-8"), text)

    def test_warnings_request_accepts_any_type(self):
        seen = []
        with unittest.mock.patch.object(wx, "http_get", lambda url, accept="": seen.append((url, accept)) or WARNINGS):
            wx.sources()["warnings"][0]()
        self.assertTrue(seen[0][0].endswith("meteoalarm-legacy-atom-cyprus"))
        self.assertIn("*/*", seen[0][1], "MeteoAlarm answers 406 to atom+xml alone")

    def test_models_disagree(self):
        def spread(tail, usual=(0, 0, 0)):
            columns = {f"temperature_2m_max_{m}": [20 + usual[k]] * 7 + [t[k] for t in tail] for k, m in enumerate(wx.COMPARED)}
            return wx.json_part("models", {"daily": {"time": [f"2026-12-{n:02}" for n in range(20, 27 + len(tail))], **columns}}, NOW)["spread"]
        self.assertEqual(spread([(14, 18, 15), (14, 16, 15)]), [{"date": "2026-12-27", "low": 14, "high": 18, "sure": False}, {"date": "2026-12-28", "low": 14, "high": 16, "sure": True}])
        self.assertTrue(spread([(24, 19, 20)], (4, -1, 0))[0]["sure"], "they always differ here")
        self.assertTrue(spread([(20, 20, 20)], (4, 0, 0))[0]["sure"], "and today they agree")
        self.assertEqual(spread([(14, None, 19)])[0]["sure"], False, "two are enough")
        self.assertIsNone(spread([(14, None, None)]), "nothing to compare with")
        self.assertIsNone(wx.json_part("models", {}, NOW)["spread"])
        self.assertEqual(wx.cost("open-meteo.com", wx.models_url()), 2.5)
        self.assertEqual(wx.cost("open-meteo.com", wx.FORECAST_URL + "?daily=a,b,c,d,e&models=x,y,z"), 1.5)

    def test_ensemble(self):
        times = [time.strftime("%Y-%m-%dT%H:%M", time.gmtime(NOW // 86400 * 86400 + 3600 * n)) for n in range(72)]
        midnight = NOW // 86400 * 86400
        # rain between 6 and 7 of the second day: stamped 7:00
        member = lambda mm: [mm if n == 31 else 0.0 for n in range(72)]  # noqa: E731
        hourly = {"time": times, **{f"precipitation_member{n:02}_ecmwf_ifs025_ensemble": member(2.0 if n < 10 else 0.5 if n < 20 else 0) for n in range(40)},
                  **{f"precipitation_member{n:02}_icon_seamless_eps": member(2.0) for n in range(5)}}
        found = wx.json_part("ensemble", {"hourly": hourly, "utc_offset_seconds": 0}, NOW)["ensemble"]
        self.assertIn({"time": midnight + 86400, "hours": 24, "ecmwf": 50, "ecmwf_1mm": 25}, found, "too few members of the other one")
        self.assertEqual([(r["time"] - midnight) // 3600 for r in found if r["hours"] == 6 and r["ecmwf"]], [30], "the hour belongs to the quarter it began in")
        self.assertTrue(all(r["time"] >= NOW for r in found))
        self.assertEqual(wx.cost("open-meteo.com", wx.ensemble_url()), wx.ENSEMBLE_COST)
        self.assertEqual(wx.read_ensemble({}, NOW), [])

    def test_source_urls(self):
        self.assertIn("wind_speed_unit=ms", wx.forecast_url())
        self.assertIn("relative_humidity_2m", wx.forecast_url().split("hourly=")[1].split("&")[0])
        self.assertIn("latitude=34.7754", wx.forecast_url())
        self.assertEqual(set(wx.sources()), {"forecast", "models", "ensemble", "air_quality", "air_global", "air_silam", "metar", "official", "warnings"})
        self.assertEqual([wx.optional(v) for v in ("off", "None", "-", "LCPH", "")], ["", "", "", "LCPH", ""])


class LessonsTest(unittest.TestCase):
    """Our own forecast: the models without their usual mistakes, shown only when it has been closer than Open-Meteo."""
    MISS = {"best_match": 2.0, "ecmwf_ifs025": -1.0, "gfs_seamless": 3.0, "icon_seamless": 0.0}

    def learn(self, days=60, miss=None, noise=0.0):
        zone, first = "Asia/Nicosia", datetime(2026, 10, 1)
        times = [first + timedelta(hours=h) for h in range(24 * days)]
        true = lambda t: 15 + (t.hour if t.hour < 13 else 24 - t.hour) / 2 + t.toordinal() % 5  # noqa: E731
        rainy = lambda t: t.toordinal() % 3 == 0  # noqa: E731
        hourly = {"time": [t.strftime("%Y-%m-%dT%H:%M") for t in times]}
        for k, (m, off) in enumerate((miss or self.MISS).items()):
            hourly[f"temperature_2m_previous_day1_{m}"] = [true(t) + off + noise * ((t.toordinal() * (k + 3)) % 7 - 3) for t in times]
            hourly[f"precipitation_previous_day1_{m}"] = [0.1 if rainy(t) or k == 0 and t.toordinal() % 3 == 1 else 0 for t in times]
        csv_ = "station,valid,tmpc,wxcodes\n" + "".join(
            f"LCPH,{t.replace(tzinfo=ZoneInfo(zone)).astimezone(timezone.utc):%Y-%m-%d %H:%M},{true(t)},{'-SHRA' if rainy(t) and t.hour == 5 else 'VCTS' if t.hour == 9 else 'M'}\n" for t in times)
        return we.lessons({"hourly": hourly}, we.days_seen(wx.read_past_metar(csv_), zone), "LCPH")

    def test_usual_mistakes_are_taken_off(self):
        found = self.learn()
        self.assertEqual((found["station"], found["days"], found["error"], found["open_meteo"]), ("LCPH", 39, 0, 2))
        self.assertEqual([found["models"][m][1][0] for m in wx.LEARN_FROM], list(self.MISS.values()))
        self.assertEqual(found["rain"], {"4": [20, 20], "1": [0, 20], "0": [0, 20]}, "a thunderstorm in the vicinity is not here")
        daily = [{"date": "2026-12-01", "temperature_min": 12, "temperature_max": 22, "precipitation": 3}, {"date": "2026-12-02", "temperature_min": None, "temperature_max": 20, "precipitation": 0}]
        columns = {"time": ["2026-11-30", "2026-12-01", "2026-12-02", "2026-12-03"]}
        for m, off in list(self.MISS.items())[1:]:
            columns |= {f"temperature_2m_max_{m}": [20 + off] * 4, f"temperature_2m_min_{m}": [10 + off, 10 + off, None, 10], f"precipitation_sum_{m}": [0, 0, 0, 0]}
        got = wx.own_forecast(found, {"daily": columns}, daily)
        self.assertEqual(got["own"], {"station": "LCPH", "days": 39, "error": 0, "open_meteo": 2, "list": [{"date": "2026-12-01", "temperature_min": 10, "temperature_max": 20}], "hours": []})
        self.assertEqual(got["rain_check"], [{"date": "2026-12-01", "models": 1, "of": 4, "came": 0, "days": 20}, {"date": "2026-12-02", "models": 0, "of": 4, "came": 0, "days": 20}])

    def hourly_lesson(self, days=80, hours=range(24), sparse=False, extra=None):
        """Open-Meteo is 3 degrees wrong in the afternoon only; the others are 1 degree too warm all day."""
        times = [datetime(2026, 9, 1) + timedelta(hours=h) for h in range(24 * days)]
        off = lambda m, t: (3 if 12 <= t.hour < 18 else 0) if m == "best_match" else (extra or {}).get(m, 1 + (t.toordinal() * 7 % 5 - 2) / 2)  # noqa: E731
        hourly = {"time": [t.strftime("%Y-%m-%dT%H:%M") for t in times], **{f"temperature_2m_previous_day1_{m}": [10 + t.hour / 4 + off(m, t) for t in times] for m in (*wx.LEARN_FROM, *(extra or {}))}}
        reports = {t.strftime("%Y-%m-%d %H:%M"): [10 + t.hour / 4, None if sparse else ""] for t in times if t.hour in hours}
        return we.lessons({"hourly": hourly}, {} if sparse else we.days_seen(reports, "UTC"), "x", we.hours_seen(reports, "UTC"), sparse)

    def test_every_hour_has_its_own_mistake(self):
        found = self.hourly_lesson()
        self.assertLess(found["hours"]["error"], .5 * found["hours"]["open_meteo"])
        bias = found["hours"]["models"]["best_match"][0]
        self.assertTrue(bias[14] > 2.5 and bias[3] < .4, bias)
        noon = datetime(2026, 12, 1, 14, tzinfo=timezone.utc).timestamp()
        models = {"hourly": {"time": ["2026-12-01T14:00"], **{f"temperature_2m_{m}": [21] for m in wx.COMPARED}}}
        got = wx.own_hours(found["hours"], models["hourly"], [{"time": noon, "temperature": 23.0}, {"time": noon + 3600, "temperature": 23.0}], 0)
        self.assertEqual([h["time"] for h in got], [noon], "an hour of which only one model speaks is left as it is")
        self.assertAlmostEqual(got[0]["temperature"], 20, 0)
        self.assertEqual(wx.own_hours(None, models["hourly"], [{"time": noon, "temperature": 23.0}], 0), [])

    def test_a_station_that_reports_every_three_hours(self):
        found = self.hourly_lesson(hours=range(0, 24, 3), sparse=True)
        self.assertTrue(found["models"] and found["hours"])
        self.assertEqual((found["rain"], found["snow"]), ({}, {}), "it does not tell the rain")
        self.assertIsNone(self.hourly_lesson(hours=(0, 6, 12), sparse=True)["models"], "too few reports in a day")

    def test_more_models_only_where_they_help(self):
        self.assertIn(wx.EXTRA[0], self.hourly_lesson(extra={wx.EXTRA[0]: 0})["models"])
        self.assertNotIn(wx.EXTRA[1], self.hourly_lesson(extra={wx.EXTRA[0]: 0})["models"], "it has no past here")
        self.assertEqual(tuple(self.hourly_lesson()["models"]), wx.LEARN_FROM)

    def chances(self, rains, said=90, dry=0, days=90):
        """Every fourth hour the model says `said` %, and it rains in `rains` of ten of them; in the others in `dry` of ten."""
        times = [datetime(2026, 9, 1) + timedelta(hours=h) for h in range(24 * days)]
        wet = lambda i: i // 4 * 7 % 10 < rains if i % 4 == 0 else i * 7 % 10 < dry  # noqa: E731
        hourly = {"time": [(t + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M") for t in times], "probability": [said if i % 4 == 0 else 0 for i in range(len(times))]}
        return we.chance_lessons(hourly, {t.strftime("%Y-%m-%d %H:%M"): [10, "-RA" if wet(i) else ""] for i, t in enumerate(times)}, "UTC")

    def test_a_chance_is_what_came_true(self):
        table = self.chances(4)["hour"]
        self.assertTrue(38 <= wx.chance_of(table, 90) <= 44, table)
        self.assertEqual((wx.chance_of(table, 0), wx.chance_of(table, None), wx.chance_of(None, 50)), (0, None, None))
        self.assertTrue(15 < wx.chance_of(table, 45) < 25, "between the steps along a line")
        self.assertIsNone(self.chances(9)["hour"], "the model is as good")
        self.assertIsNone(self.chances(4, dry=3)["hour"], "snowflakes on dry days")
        self.assertIsNone(self.chances(4, days=40)["hour"], "too few days")
        self.assertEqual([y for _, y in we.chance_table([(2, True), (40, False), (95, True)] * 20, 0)], [100, 100, 100], "never falling")
        hourly, daily = [{"precipitation_probability": 90}], [{"precipitation_probability": 90} for _ in range(6)]
        wx.rain_chances({"hour": table, "half": None, "day": [[90, 77]]}, hourly, daily)
        self.assertEqual((hourly[0]["chance_half"], [d.get("chance") for d in daily]), (None, [77] * 4 + [None] * 2))

    def test_the_mistake_of_now_lasts_for_a_while(self):
        rnd, miss, now = random.Random(1), {}, 0.0
        for h in range(1500):
            now = 0.8 * now + rnd.gauss(0, 1)
            miss[h] = now
        found = we.fresh_weights(miss)
        self.assertTrue(0.6 < found[0] < 0.8 and found == sorted(found, reverse=True) and found[5] < 0.35, found)
        self.assertIsNone(we.fresh_weights({h: rnd.gauss(0, 1) for h in range(1500)}), "tomorrow's mistake has nothing to do with today's")
        self.assertEqual((we.fresh_weights({}), we.fresh_weights({h: 1.0 for h in range(50)})), (None, None))
        rare = we.fresh_weights({h: v for h, v in miss.items() if h % 3 == 0})
        self.assertTrue(rare is None or rare[0] > rare[2], "a station that reports every three hours")

    def test_next_hours_follow_the_thermometer(self):
        at = 1798603200
        fresh = {"station": "LCPH", "weights": [0.7, 0.5, 0.4, 0.3, 0.2, 0.1], "hours": [{"time": at + 3600 * h, "temperature": 11.0} for h in range(-2, 9)]}
        seen = [{"id": "LCPH", "time": at + 1800, "temperature": 8.0}]
        got = {round((h["time"] - at) / 3600): h["temperature"] for h in wx.fresh_hours(fresh, seen)}
        self.assertEqual([got.get(h) for h in (0, 1, 2, 7, 8)], [8.9, 8.9, 9.2, 10.8, None])
        for odd in ([], [{"id": "LCLK", "time": at, "temperature": 8}], [dict(seen[0], temperature=None)], [dict(seen[0], temperature=-9)], [dict(seen[0], time=at - 9 * 3600)]):
            self.assertEqual(wx.fresh_hours(fresh, odd), [], odd)

    def test_the_next_hours_in_the_document(self):
        at = NOW // 3600 * 3600
        hours = [{"time": at + 3600 * h, "temperature": 11.0} for h in range(9)]
        for own, key in (({"hours": hours}, "own"), (None, "near"), ({"hours": []}, "near")):
            body = json.dumps({"own": own, "hourly": hours, "official": None, "fresh": {"station": "LCPH", "weights": [0.5] * 6, "hours": hours}})
            poller = unittest.mock.Mock(place=dict(wx.HOME, id="paphos"), idle=0, **{"api.return_value": body, "fresh.return_value": None})
            places = wx.Places(poller, [{"id": "paphos", "name": "x", "latitude": wx.HOME["latitude"], "longitude": wx.HOME["longitude"]}], stations=[])
            places.around = lambda *a: [{"id": "LCPH", "time": at, "temperature": 9.0}]
            doc = json.loads(places.document("paphos"))
            self.assertNotIn("fresh", doc)
            self.assertEqual([h["temperature"] for h in doc[key]["hours"][:2]], [10.0, 10.0], key)
            self.assertEqual("near" in doc, key == "near")

    def test_the_rain_of_all_models_together(self):
        """The first model promises 60 % every day; that it rains is seen only from the amounts of all of them."""
        days = [datetime(2026, 9, 1) + timedelta(days=d) for d in range(100)]
        wet = lambda t: t.toordinal() * 7 % 10 < 3  # noqa: E731
        times = [d + timedelta(hours=h) for d in days for h in range(24)]
        hourly = {"time": [t.strftime("%Y-%m-%dT%H:%M") for t in times], "probability": [60] * len(times),
                  **{f"precipitation_previous_day1_{m}": [0.2 if wet(t) else 0 for t in times] for m in wx.LEARN_FROM}}
        reports = {t.strftime("%Y-%m-%d %H:%M"): [10, "-RA" if wet(t) and t.hour == 5 else ""] for t in times}
        curve = we.chance_lessons(hourly, reports, "UTC")["amount"]
        self.assertTrue(wx.chance_by_amount(curve, 0) < 10 and wx.chance_by_amount(curve, 5) > 90, curve)
        daily = [{"date": "2026-12-01", "precipitation_probability": 60, "precipitation": 5}, {"date": "2026-12-02", "precipitation_probability": 60, "precipitation": 0}]
        models = {"time": ["2026-12-01", "2026-12-02"], **{f"precipitation_sum_{m}": [5, 0] for m in wx.COMPARED}}
        hour = [{"time": datetime(2026, 12, 2, 5, tzinfo=timezone.utc).timestamp(), "precipitation_probability": 40}]
        wx.rain_chances({"hour": [[0, 0], [100, 100]], "amount": curve}, hour, daily, models)
        self.assertTrue(daily[0]["chance"] > 90 and daily[1]["chance"] == 40, "a day is not drier than its hour")
        wx.rain_chances({"day": [[60, 33]], "amount": curve}, hour, daily, {})
        self.assertEqual(daily[0]["chance"], 33, "too few models: the counted chance of one")
        self.assertIsNone(we.amount_curve([(1, True)] * 40), "never dry")
        self.assertIsNone(we.amount_curve([(1, False), (0, True)] * 20), "more rain promised, less rain came")
        self.assertIsNone(we.chance_lessons({k: v for k, v in hourly.items() if "icon" not in k}, reports, "UTC")["amount"], "three models are too few")

    def test_thermometer_and_rain_of_two_stations(self):
        town, airport = {"id": "27612"}, {"id": "UUWW"}
        asked, days = [], {"UUWW": 0, "27612": 0}

        def read(s):
            asked.append(s["id"])
            return {**wx.NOTHING_LEARNT, "station": s["id"], "days": days[s["id"]]}, None, {"hourly": {}}, {}
        with unittest.mock.patch.object(we, "thermometers", lambda p: p["t"]), unittest.mock.patch.object(we, "nearest", lambda *a: airport):
            learn = lambda *stations: (asked.clear(), we.learn_place({"timezone": "UTC", "t": stations}, read), list(asked))[1:]  # noqa: E731
            found, order = learn(town)
            self.assertEqual((order, found["station"], found["seen"]), (["UUWW", "27612"], "27612", None))
            self.assertEqual(learn(airport, town)[0]["station"], "27612", "the airport has no full days")
            days["UUWW"] = 60
            self.assertEqual(learn(airport, town)[0]["station"], "UUWW")

    def test_only_what_teaches_is_collected(self):
        first, second, rain = {"id": "LLIB"}, {"id": "40100"}, {"id": "LLHA"}
        asked, known = [], {}
        with unittest.mock.patch.object(wx, "PAST", types.SimpleNamespace(collect=lambda s, zone: asked.append(s["id"]))), \
                unittest.mock.patch.object(wx, "TAUGHT", types.SimpleNamespace(lessons=lambda p: {**wx.NOTHING_LEARNT, **known})):
            for known, expected in (({}, ["LLHA", "LLIB", "40100"]), ({"days": 60, "station": "LLIB"}, ["LLHA", "LLIB"]), ({"days": 60, "station": "40100"}, ["LLHA", "40100"])):  # noqa: B007
                asked.clear()
                wx.collect_past({"id": "x", "timezone": "UTC"}, [first, second], rain)
                self.assertEqual(asked, expected)

    def test_promised_snow_is_checked_apart(self):
        days = [f"2026-11-{d:02}" for d in range(1, 31)]
        hourly = {"time": [f"{d}T{h:02}:00" for d in days for h in range(24)]}
        for k, m in enumerate(wx.LEARN_FROM):  # even days: snow by everybody; odd ones: by the first model only
            hourly[f"temperature_2m_previous_day1_{m}"] = [-3] * 720
            hourly[f"precipitation_previous_day1_{m}"] = [0.1] * 720
            hourly[f"snowfall_previous_day1_{m}"] = [0.1 if i // 24 % 2 == 0 or k == 0 else 0 for i in range(720)]
        csv_ = "station,valid,tmpc,wxcodes\n" + "".join(
            f"UUWW,{d} {h:02}:00,-3,{('-SN' if i % 2 == 0 else '-RA' if i % 4 == 1 else 'M') if h == 6 else 'M'}\n" for i, d in enumerate(days) for h in range(24))
        found = we.lessons({"hourly": hourly}, we.days_seen(wx.read_past_metar(csv_), "UTC"), "UUWW")
        self.assertEqual(found["snow"], {"4": [15, 15], "1": [0, 15]}, "rain is no snow")
        columns = {"time": ["2026-12-01", "2026-12-02"], **{f"snowfall_sum_{m}": [2, 0] for m in wx.COMPARED}}
        daily = [{"date": "2026-12-01", "snowfall": 1.5}, {"date": "2026-12-02", "snowfall": 0}]
        self.assertEqual(wx.own_forecast(found, {"daily": columns}, daily)["snow_check"], [{"date": "2026-12-01", "models": 4, "of": 4, "came": 15, "days": 15}])

    def test_days_of_the_airport_are_given_to_the_reader(self):
        with tempfile.TemporaryDirectory() as folder, unittest.mock.patch.object(wx, "DATA_DIR", folder), unittest.mock.patch.object(wx, "TAUGHT", wx.Taught()):
            places = types.SimpleNamespace(pollers={}, main=types.SimpleNamespace(place={"id": "paphos"}))
            self.assertIsNone(wx.Places.days_seen(places, "paphos"), "nothing is learnt yet")
            with contextlib.closing(we.open_db()) as db, db:
                we.teach(db, "place:paphos", {"station": "LCPH", "seen": {"2026-12-26": (5, 18, True, False)}}, NOW)
            self.assertEqual(wx.Places.days_seen(places, "paphos"), {"station": "LCPH", "days": {"2026-12-26": [5, 18, True, False]}})
            with open(os.path.join(folder, wx.ENGINE_DB), "wb") as f:
                f.write(b"not a database")
            self.assertIsNone(wx.Places.days_seen(places, "paphos"), "a broken file is as none")

    def test_an_hour_is_named_by_its_start(self):
        raw = {"time": [0, 3600, 7200, 10800], "temperature_2m": [1, 2, 3, 4], "precipitation": [9, 0, 5, 0], "precipitation_probability": [90, 10, 80, 5],
               "wind_gusts_10m": [7, 8, 20, 9], "weather_code": [61, 45, 63, 2]}
        self.assertEqual(wx.hours_by_start(raw), {"time": [0, 3600, 7200], "temperature_2m": [1, 2, 3], "precipitation": [0, 5, 0], "precipitation_probability": [10, 80, 5],
                                                  "wind_gusts_10m": [8, 20, 9], "weather_code": [45, 63, 2]}, "the rain stamped 02:00 fell from 01:00 to 02:00; fog is of the moment")
        self.assertEqual(wx.hours_by_start({}), {})
        self.assertIn("forecast_hours=%d" % (wx.FORECAST_HOURS + 1), wx.forecast_url())

    def test_hours_just_gone(self):
        n = wx.PAST_HOURS + wx.FORECAST_HOURS + 1
        hourly = {"time": list(range(n)), "temperature_2m": [-4] * 60 + [2] * 3 + [-4] * (n - 63), "precipitation": [0] * n, "snowfall": [0.5] * n, "snow_depth": [0.05] * n}
        data = wx.read_forecast(json.dumps({"hourly": hourly}))
        self.assertEqual((data["hourly"]["time"][0], len(data["hourly"]["snowfall"])), (wx.PAST_HOURS, wx.FORECAST_HOURS), "the first hour is still the current one")
        self.assertEqual(wx.json_past_hours(data["past_hourly"]), {"snow_before": 6.0, "thaw_before": True})
        self.assertFalse(wx.json_past_hours(dict(data["past_hourly"], temperature_2m=[2] * 3 + [-4] * (wx.PAST_HOURS - 3)))["thaw_before"], "it thawed three days ago")
        cold = dict(data["past_hourly"], temperature_2m=[-4] * wx.PAST_HOURS)
        self.assertFalse(wx.json_past_hours(cold)["thaw_before"])
        self.assertEqual(wx.json_past_hours(None), {"snow_before": None, "thaw_before": None})

    def test_a_flat_without_heating(self):
        def flat(first, hole=None):  # three days of 10 degrees, then 4; the first hour of the forecast is `first` o'clock
            times = [f"2026-12-{27 + (first + i) // 24:02d}T{(first + i) % 24:02d}:00" for i in range(72 + 24)]
            hourly = {"time": times, "temperature_2m": [10] * 72 + [4] * 24}
            if hole is not None:
                hourly["temperature_2m"][hole] = None
            return wx.flat_temperature({"past_hourly": {k: v[:72] for k, v in hourly.items()}, "hourly": {k: v[72:] for k, v in hourly.items()}}, 7200)
        self.assertEqual(flat(20), {"day": 19.2, "morning": 16.6}, "twelve cold hours until 8:00")
        self.assertEqual(flat(8), {"day": 19.2, "morning": 17.2}, "at 8:00 it is this morning")
        self.assertIsNone(flat(20, hole=50))
        self.assertIsNone(wx.flat_temperature({"hourly": {"time": []}}, 7200))
        self.assertIn("past_hours=72", wx.forecast_url())

    def test_nothing_is_shown_without_a_proof(self):
        self.assertIsNone(self.learn(40)["models"], "too few days")
        self.assertIsNone(self.learn(miss=dict.fromkeys(self.MISS, 0.0))["models"], "Open-Meteo is as good")
        self.assertEqual(we.lessons({}, {})["days"], 0)
        self.assertEqual(wx.own_forecast(we.lessons({}, {}), {}, []), {"own": None, "rain_check": None, "snow_check": None})

    def test_past_days_are_asked_once_and_kept(self):
        now, asked = [datetime(2026, 12, 27, 12, tzinfo=timezone.utc).timestamp()], []

        def source(url, *a, **k):
            asked.append(url)
            if len(asked) > 6:
                raise OSError("no answer")
            day = 26 if len(asked) < 4 else 27
            if "iastate" in url:
                return "station,valid,tmpc,wxcodes\n" + "".join(f"LCPH,2026-12-{day} {h:02}:00,{h},{'-RA' if h == 3 else 'M'}\n" for h in range(22))
            if "precipitation_probability" in url:
                return json.dumps({"hourly": {"time": [f"2026-12-{day}T00:00"], "precipitation_probability": [day], **({"cloud_cover_previous_day1": [day]} if "cloud_cover" in url else {})}})
            return json.dumps({"hourly": {"time": [f"2026-12-{day}T00:00"], **{f"temperature_2m_previous_day1_{m}": [day] for m in wx.EXTRA}}})
        with tempfile.TemporaryDirectory() as folder, unittest.mock.patch.object(wx, "http_get", source), unittest.mock.patch.object(wx, "DATA_DIR", folder):
            get = lambda: (wx.Past(lambda: now[0], 0).collect({"id": "LCPH", "latitude": 1, "longitude": 2}, "UTC"), we.kept("LCPH", "UTC", now[0]))[1]  # noqa: E731 - every time as after a restart
            get()
            both = ({"hourly": {"time": ["2026-12-26T00:00", "2026-12-27T00:00"], **{f"temperature_2m_previous_day1_{m}": [26, 27] for m in wx.EXTRA}, "probability": [26, 27], "cloud_cover_previous_day1": [26, 27]}},
                    {f"2026-12-{day} {h:02}:00": [h, "-RA" if h == 3 else ""] for day in (26, 27) for h in range(22)})
            self.assertEqual(we.days_seen(get()[1], "UTC"), {"2026-12-26": (0, 21, True, False), "2026-12-27": (0, 21, True, False)})
            self.assertEqual(get(), both, "the sources are silent: the kept days are used")
            now[0] += 30 * 86400
            self.assertRaises(OSError, get)
        self.assertTrue("month1=8" in asked[0] and "past_days=120" in asked[1] and "month1=12" in asked[3] and "past_days=7" in asked[4])

    def test_past_years_are_fetched_once(self):
        now, asked = [datetime(2026, 12, 27, tzinfo=timezone.utc).timestamp()], []
        place = {"id": "paphos", "latitude": 34.77, "longitude": 32.42, "timezone": "Asia/Nicosia"}

        def source(url, *a, **k):
            asked.append(url)
            return json.dumps({"hourly": {"time": ["t"] * 8760, "temperature_2m": [1.5] * 8760, "precipitation": [0] * 8760}})
        places = unittest.mock.Mock(pollers={"paphos": 1}, stations=[{"id": "LCPH"}])
        with tempfile.TemporaryDirectory() as folder, unittest.mock.patch.object(wx, "http_get", source), unittest.mock.patch.object(wx, "DATA_DIR", folder), \
                unittest.mock.patch.object(wx, "HOSTS", unittest.mock.Mock(**{"used.return_value": 0.1})) as hosts:
            years = wx.Years([place], lambda: now[0])
            self.assertEqual([y for _, y in years.wanted()], [2025, 2024])
            while years.step():
                pass
            self.assertEqual((len(asked), years.years("paphos")), (2, [2024, 2025]))
            now[0] += 13 * 86400
            hosts.used.return_value = 0.35
            self.assertFalse(years.step(), "the limit is for the weather first")
            self.assertEqual([y for _, y in years.wanted()], [2026], "a year is over")
            self.assertEqual(wx.archive_answer(places, "", "", ""), {"years": {"paphos": [2024, 2025]}})
            self.assertEqual(wx.archive_answer(places, "paphos", "2024", "")["hourly"]["temperature_2m"][0], 1.5)
            for no in (("paphos", "2026", ""), ("../x", "2020", ""), ("paphos", "../1", ""), ("", "", "../../x"), ("", "", "LCPH")):
                self.assertIsNone(wx.archive_answer(places, *no))
        self.assertAlmostEqual(wx.cost("open-meteo.com", wx.archive_url(place, 2025)), 26.07, 2)

    def test_only_an_airport_nearby(self):
        near = {"id": "LCPH", "latitude": wx.LATITUDE + .05, "longitude": wx.LONGITUDE}
        with unittest.mock.patch.object(wx, "STATIONS", [dict(near, latitude=wx.LATITUDE + 1), near, dict(near, id="17600"), dict(near, country="ru")]):
            self.assertEqual([s["id"] for s in wx.thermometers(wx.HOME)], ["LCPH", "17600"])
            self.assertEqual([s["id"] for s in wx.thermometers(dict(wx.HOME, learn="17600"))], ["17600"])
            with unittest.mock.patch.object(wx, "DATA_DIR", "x"):
                self.assertIn("lessons", wx.sources())
            self.assertNotIn("lessons", wx.sources(), "there is no place to keep the past")
            self.assertEqual(wx.thermometers(dict(wx.HOME, id="il-haifa")), [])
        far = dict(near, latitude=wx.LATITUDE + .23)  # 26 km
        with unittest.mock.patch.object(wx, "STATIONS", [far, dict(near, id="17600")]):
            self.assertEqual((wx.thermometers(wx.HOME)[0]["id"], wx.nearest(wx.HOME, wx.RAIN_RADIUS, False)), ("17600", far), "the thermometer of the town, the rain of the airport")
        self.assertNotIn("lessons", wx.sources())
        self.assertAlmostEqual(wx.cost("open-meteo.com", wx.past_forecasts_url(near, "Asia/Nicosia")), 15.43, 1)


class IdleTest(unittest.TestCase):
    """IDLE_SECONDS: only the places with users are polled at the normal pace."""

    def setUp(self):
        self.now, self.asked, self.broken = [float(NOW)], [], set()

        def source(place, name, data, build=wx.no_metrics):
            def fetch():
                self.asked.append((place, name))
                if name in self.broken:
                    raise OSError("no answer")
                return data
            return fetch, build
        clock = lambda: self.now[0]
        self.main = wx.Poller({"forecast": source("paphos", "forecast", FORECAST, wx.build_forecast), "warnings": source("paphos", "warnings", WARNINGS),
                               "metar": source("paphos", "metar", METAR, wx.build_metar)}, clock, idle=86400)
        self.places = wx.Places(self.main, [
            {"id": "paphos", "name": "Paphos", "latitude": wx.LATITUDE, "longitude": wx.LONGITUDE},
            {"id": "limassol", "name": "Limassol", "latitude": 34.7, "longitude": 33.0},
            {"id": "ru-moscow", "name": "Moscow", "latitude": 55.7, "longitude": 37.6, "roshydromet_area": "Moscow"}],
            lambda p: wx.Poller({"forecast": source(p["id"], "forecast", FORECAST), "metar": source(p["id"], "metar", METAR)}, clock, p, idle=86400),
            stations=[{"id": "UUWW", "name": "Vnukovo", "latitude": 55.6, "longitude": 37.3, "country": "ru"},
                      {"id": "LCPH", "name": "Paphos", "latitude": 34.7, "longitude": 32.5}])
        for country, poller in self.places.instruments.items():
            s, = poller.sources
            s.fetch, s.build = source("stations " + (country or "cy"), "metar", {})

    def day(self, reader, place="limassol", step=1800):
        """Requests of a day when somebody comes every half an hour and the schedule of the main place runs."""
        self.asked.clear()
        for _ in range(86400 // step):
            self.now[0] += step
            self.main.refresh()
            if place:
                self.places.document(place, reader)
        return {k: self.asked.count(k) for k in self.asked}

    def test_without_users_once_a_day(self):
        self.assertEqual(self.day("", None), {("paphos", n): 1 for n in ("forecast", "warnings", "metar")})
        found = self.day("")
        self.assertEqual(found[("limassol", "forecast")], 1)
        self.assertEqual(max(found.values()), 1, "a look at the web page does not make the place used")
        doc = json.loads(self.places.document("limassol"))
        self.assertEqual(doc["generated_at"], doc["sources"]["forecast"]["updated"], "the reader sees how old it is")
        self.assertLess(doc["generated_at"], self.now[0] - 3600)
        self.assertTrue(self.main.healthy(), "a day-old forecast of an unused place is not a failure")
        self.assertNotIn("weather_temperature_celsius", self.main.metrics()[0], "but the graphs do not draw it as the current one")
        self.assertIn('weather_place_active{location="Paphos"} 0', self.main.metrics()[0])
        self.assertEqual(self.places.silence(), "", "nobody to warn")

    def test_users_get_fresh_data_and_only_their_country_is_polled(self):
        self.day("")
        found = self.day("user")
        self.assertEqual((found[("limassol", "forecast")], found[("limassol", "metar")], found[("paphos", "warnings")]), (48, 48, 48))
        self.assertLessEqual(found.get(("paphos", "forecast"), 0), 1, "the warnings are shared, the forecast of the main place is not")
        self.assertFalse([k for k in found if "moscow" in k[0] or k[0] == "stations ru"])
        self.assertIn('place="limassol"', self.places.silence())
        self.assertNotIn('moscow', self.places.silence())

    def test_a_check_leaves_the_models_alone(self):
        self.day("user")
        found = self.day("check", step=3600)
        self.assertEqual((found[("limassol", "forecast")], found[("limassol", "metar")]), (4, 24))
        self.assertTrue(json.loads(self.places.document("limassol", "check"))["sources"]["forecast"]["ok"])

    def test_used_main_place_is_polled_on_schedule_until_the_users_leave(self):
        self.now[0] += 86400
        self.places.document("paphos", "user")
        self.asked.clear()
        for _ in range(48):
            self.now[0] += 900
            self.main.refresh()
        self.assertEqual(self.asked.count(("paphos", "forecast")), wx.ACTIVE_SECONDS // 900 - 1)

    def test_failures_are_repeated_less_and_less_often(self):
        self.broken.add("forecast")
        self.day("", None, 300)
        self.assertLess(self.asked.count(("paphos", "forecast")), 100)
        self.now[0] += 86400
        src, gaps = self.main.sources[0], []
        src.failures = 0
        for _ in range(4):
            self.main.poll(src)
            gaps.append(src.next_at - self.now[0])
        self.assertEqual(gaps, [300, 600, 900, 900])
        src.fetch = unittest.mock.Mock(side_effect=urllib.error.HTTPError("u", 429, "", None, None))
        self.main.poll(src)
        self.assertEqual(src.next_at - self.now[0], 3600, "asked to come later")

    def test_page_that_did_not_change_is_no_failure(self):
        page = wx.SharedPage("https://example.org/", 0)
        same = urllib.error.HTTPError("u", 304, "Not Modified", None, None)
        with unittest.mock.patch.object(wx, "http_get", side_effect=[same, "page", same]):
            with self.assertRaises(urllib.error.HTTPError):
                page.get()
            self.assertEqual([page.get(), page.get()], ["page", "page"])

    def test_reader_that_hung_up_is_not_logged(self):
        server = wx.Server(("127.0.0.1", 0), wx.make_handler(self.main))
        try:
            for error, expected in ((ConnectionResetError(), 0), (ValueError(), 1)):
                with unittest.mock.patch.object(ThreadingHTTPServer, "handle_error") as said:
                    try:
                        raise error
                    except Exception:
                        server.handle_error(None, ("127.0.0.1", 1))
                self.assertEqual(said.call_count, expected)
        finally:
            server.server_close()

    def test_host_that_refused_is_left_alone(self):
        now, sent = [0.0], []
        refusal = urllib.error.HTTPError("u", 429, "", {"Retry-After": "600"}, None)
        with unittest.mock.patch.object(wx, "HOSTS", wx.Hosts(lambda: now[0])), \
                unittest.mock.patch.object(wx.urllib.request, "urlopen", side_effect=lambda *a, **k: sent.append(1) or (_ for _ in ()).throw(refusal)):
            for wait, expected in ((0, 1), (500, 1), (101, 2)):
                now[0] += wait
                with self.assertRaises(OSError):
                    wx.http_get("https://api.example.org/x?place=1")
                self.assertEqual(len(sent), expected)
            self.assertIn('weather_requests_total{host="api.example.org"} 2', wx.HOSTS.metrics())

    def test_limits_of_the_services_are_kept(self):
        """A quarter of every limit is never used, and the places without users stop much earlier."""
        self.assertEqual(wx.cost("open-meteo.com", "https://api.open-meteo.com/v1/forecast?hourly=a,b,c"), 1)
        self.assertGreater(wx.cost("open-meteo.com", wx.forecast_url()), 3, "more than 30 variables are more than 3 calls")
        self.assertEqual(wx.cost("api.mymemory.translated.net", wx.TRANSLATE_URL + "?q=abcde&langpair=tr|en"), 5)
        now = [0.0]

        def spend(hosts, host, url, step):
            n = 0
            try:
                while n < 20000:
                    hosts.ask(host, url)
                    n, now[0] = n + 1, now[0] + step
            except OSError:
                pass
            return n
        ten = "https://api.open-meteo.com/v1/forecast?hourly=" + ",".join("v" * 10)
        for host, step, idle, expected in (("api.open-meteo.com", 0, False, 450), ("api.open-meteo.com", 0, True, 240), ("marine-api.open-meteo.com", 0.5, False, 3750),
                                           ("api.open-meteo.com", 3, False, 7500), ("aviationweather.gov", 0, False, 75), ("example.org", 0, False, 45), ("example.org", 60, False, 750)):
            now[0], hosts = 0.0, wx.Hosts(lambda: now[0])
            hosts.reader.idle = idle
            self.assertEqual(spend(hosts, host, ten, step), expected, (host, step, idle))
        self.assertIn('weather_quota_used_ratio{host="example.org"} 0.75', hosts.metrics())
        # the turn of a window does not give the limit twice
        now[0], hosts = 59.0, wx.Hosts(lambda: now[0])
        spend(hosts, "aviationweather.gov", "", 0)
        now[0] = 61.0
        self.assertLess(spend(hosts, "aviationweather.gov", "", 0), 5)
        now[0] += 86400 * 2
        self.assertEqual(spend(hosts, "aviationweather.gov", "", 0), 75, "the next day everything is served again")

    def test_place_without_users_gives_way(self):
        with unittest.mock.patch.object(wx, "HOSTS", wx.Hosts(lambda: self.now[0])) as hosts:
            p = self.places.pollers["limassol"]
            seen = []
            p.sources[0].fetch = lambda: seen.append(hosts.reader.idle) or FORECAST
            self.places.document("limassol")
            p.touch()
            self.now[0] += 86400
            self.places.document("limassol", "user")
        self.assertEqual(seen, [True, False])

    def test_forecast_of_other_places_is_asked_less_often(self):
        made = self.places.make(wx.place_info({"id": "x", "name": "X", "latitude": 1, "longitude": 2}))
        self.assertEqual(next(s.interval for s in made.sources if s.name == "forecast"), 1800)


class StationsTest(unittest.TestCase):
    TEXT = ("27612,2026,12,26,06,00,AAXX 26061 27612 11359 80000 11032 21042 30092 40284 57004 60002 333 21036 43005==\n"
            "27612,2026,12,26,09,00,AAXX 26091 27612 41358 82203 11022 21038 30096 49988 52004 333 10111==\n"
            "27606,2026,12,26,09,00,NIL=\n")

    def test_synop(self):
        found = wx.read_synop(self.TEXT)
        self.assertEqual(list(found), ["27612"])
        s = found["27612"]
        self.assertEqual((s["temperature"], s["pressure"], s["wind_speed"]), (-2.2, 998.8, 3))
        self.assertIsNone(s["weather"], "the group is announced, but absent")
        line = "27612,2026,12,26,12,00,AAXX 26121 27612 4{}58 82203 11022 21038 30096 49988 {} 333 10111==\n"
        self.assertEqual([wx.read_synop(line.format(*x))["27612"]["weather"] for x in ((1, "76162"), (1, "79522"), (1, "71000"), (2, "52004"))], ["RA", "TSRA", "", ""])
        self.assertEqual(s["time"], datetime(2026, 12, 26, 9, tzinfo=timezone.utc).timestamp())

    def test_one_request_for_a_block(self):
        asked = []
        with unittest.mock.patch.object(wx, "http_get", lambda url, *a: asked.append(url) or self.TEXT):
            ask, _ = wx.station_sources([{"id": "27612"}, {"id": "27627"}, {"id": "37545"}])["stations_synop"]
            self.assertEqual(list(ask()), ["27612"])
        self.assertEqual([u.split("block=")[1][:3] for u in asked], ["276", "375"])

    def test_document_marks_stations_near_the_place(self):
        stations = [{"id": "LCPH", "name": "Пафос", "latitude": 34.7, "longitude": 32.5},
                    {"id": "LCLK", "name": "далеко", "latitude": 34.87, "longitude": 33.62},
                    {"id": "UUWW", "name": "другая страна", "latitude": 34.7, "longitude": 32.4, "country": "ru"}]
        main = wx.Poller({"forecast": (lambda: FORECAST, wx.build_forecast)}, clock=lambda: NOW)
        main.poll_due()
        reports = [dict(METAR[0], icaoId=s["id"]) for s in stations]
        with unittest.mock.patch.object(wx, "http_get", lambda *a, **k: json.dumps(reports)):
            places = wx.Places(main, [{"id": "paphos", "name": "Пафос", "latitude": wx.LATITUDE, "longitude": wx.LONGITUDE}], stations=stations)
            doc = json.loads(places.document("paphos"))
        self.assertEqual([(s["id"], s["near"]) for s in doc["stations"]], [("LCPH", True), ("LCLK", False)], "a station of another country tells nothing")
        self.assertIsNotNone(doc["stations"][0]["temperature"])


NO_WIND = '{"hourly": {"time": [], "wind_speed_700hPa": [], "wind_direction_700hPa": []}}'


class RadarTest(unittest.TestCase):
    """sample_radar.json.gz: the parts of a real file (Nata, 2026-12-27 17:32 UTC, a storm over the airport of Paphos) that the exporter reads, in steps of 3 dB."""
    LCPH = {"id": "LCPH", "latitude": 34.715, "longitude": 32.479}
    LCLK = {"id": "LCLK", "latitude": 34.874, "longitude": 33.617}

    @classmethod
    def setUpClass(cls):
        with gzip.open(os.path.join(HERE, "sample_radar.json.gz"), "rt") as f:
            cls.parts = {int(k): base64.b64decode(v) for k, v in json.load(f).items()}
        cls.samples = wx.radar_samples()

    def read(self, offset, size):
        return self.parts[offset][:size]

    @staticmethod
    def grid(row, col, dbz=35, size=8):
        out = bytearray(wx.RADAR_SIDE ** 2)
        for r in range(size):
            for c in range(size - r // 2):
                out[(row + r) * wx.RADAR_SIDE + col + c] = dbz
        return bytes(out)

    def test_real_picture(self):
        grid = wx.read_radar(self.read, self.samples)
        dbz, minutes, near = wx.rain_arrival(grid, None, wx.radar_place(wx.RADARS["PFO"], self.LCPH))
        self.assertGreater(dbz, 25)
        self.assertEqual((minutes, near < 5), (0, True))
        limassol = wx.radar_place(wx.RADARS["PFO"], {"latitude": 34.6786, "longitude": 33.0413})
        self.assertIsNone(wx.rain_arrival(grid, None, limassol)[1], "it was dry there")

    def test_another_file_is_refused(self):
        with self.assertRaises(ValueError):
            wx.read_radar(lambda o, n: b"<html>".ljust(n), self.samples)

    def test_motion_and_arrival(self):
        before, after = self.grid(60, 20), self.grid(58, 26)  # in 20 minutes 12 km to the east and 4 km to the north
        motion = wx.rain_motion(before, after, 1200)
        self.assertEqual(motion, (36.0, 12.0))
        self.assertIsNone(wx.rain_motion(before, self.grid(5, 100), 1200), "another rain")
        self.assertIsNone(wx.rain_motion(self.grid(60, 20, size=3), after, 1200), "too little to follow")
        dbz, minutes, near = wx.rain_arrival(after, motion, (54.5, 45.5))
        self.assertEqual(dbz, 0)
        self.assertTrue(20 <= minutes <= 45, minutes)
        self.assertTrue(20 <= near <= 32, near)
        self.assertIsNone(wx.rain_arrival(after, motion, (90, 45))[1], "it passes by")
        self.assertIsNone(wx.rain_arrival(bytes(wx.RADAR_SIDE ** 2), None, (60, 60))[2])

    def test_what_is_read_and_kept(self):
        now, grids = [NOW], [self.grid(60, 20), self.grid(58, 26), bytes(wx.RADAR_SIDE ** 2)]

        def name(at, radar="PFO"):
            return f"LONGRANGE_{radar}_{time.strftime('%Y%m%d%H%M%S', time.gmtime(at))}_00.h5"

        with tempfile.TemporaryDirectory() as folder, unittest.mock.patch.object(wx, "DATA_DIR", folder), \
                unittest.mock.patch.object(wx, "read_radar", lambda read, samples: grids.pop(0)):
            radar = wx.Radar([self.LCPH, self.LCLK], lambda: now[0], lambda url: None, lambda: NO_WIND)
            self.assertEqual([list(radar.points[r]) for r in ("PFO", "LCA")], [["LCPH"], ["LCLK"]], "every point has its nearest radar")
            self.assertFalse(radar.take(name(NOW - 7200)), "too old")
            self.assertTrue(radar.take(name(NOW - 1200)))
            self.assertFalse(radar.take(name(NOW - 1200)), "another broker tells the same")
            self.assertTrue(radar.take(name(NOW)), "it rains: every picture is read")
            now[0] += 600
            self.assertTrue(radar.take(name(NOW + 600)))
            now[0] += 600
            self.assertFalse(radar.take(name(NOW + 1200)), "it is dry around: one in a quarter of an hour is enough")
            rows = list(we.radar_rows("PFO", now[0]))
            self.assertEqual([r[1] for r in rows], [None, [36.0, 12.0], None])
            self.assertEqual(radar.document()["radars"]["PFO"]["wet_cells"], 0)
            self.assertIn('weather_radar_last_picture_timestamp_seconds{radar="PFO"}', radar.metrics())
            files = lambda: len(os.listdir(os.path.join(folder, "radar", "PFO")))  # noqa: E731
            kept = files()
            now[0] += 200 * wx.DAY
            radar.forget("PFO")
            self.assertEqual((list(we.radar_rows("PFO", now[0])), files()), ([], kept), "kept, but too old to learn from")
            now[0] += 600 * wx.DAY
            radar.forget("PFO")
            self.assertEqual(files(), 0)

    def test_wind_aloft_leads_when_the_pictures_do_not(self):
        text = json.dumps({"hourly": {"time": [NOW - 3600, NOW, NOW + 3600], "wind_speed_700hPa": [10, 40, None], "wind_direction_700hPa": [0, 270, 270]}})
        (_, east, north) = wx.read_radar_wind(text)[1]
        self.assertAlmostEqual(east, 40, msg="a west wind blows to the east")
        self.assertAlmostEqual(north, 0)
        self.assertEqual(wx.steering((36.0, 12.0), (40, 0)), (36.0, 12.0))
        self.assertEqual(wx.steering((-36.0, 12.0), (40, 0)), (40, 0), "rain does not go against the wind")
        self.assertEqual(wx.steering(None, (40, 0)), (40, 0))
        self.assertIsNone(wx.steering(None, None))
        asked = []

        def fail():
            asked.append(now[0])
            raise OSError("no answer")
        now = [NOW]
        radar = wx.Radar([], lambda: now[0], ask_wind=lambda: text)
        self.assertEqual(radar.wind_aloft(NOW), (40.0, 0.0))
        self.assertIsNone(radar.wind_aloft(NOW + 9000), "another day")
        radar = wx.Radar([], lambda: now[0], ask_wind=fail)
        for now[0] in (NOW, NOW + 60, NOW + 400):
            self.assertIsNone(radar.wind_aloft(NOW))
        self.assertEqual(asked, [NOW, NOW + 400], "a failure is repeated soon, but not at every picture")

    def test_end_of_the_rain(self):
        place, east = (60.5, 60.5), (40.0, 0.0)  # km/h: 20 km, ten cells, in half an hour
        rain = self.grid(57, 54)
        end = wx.rain_end(rain, east, place)
        self.assertTrue(6 <= end <= 30, end)
        self.assertIsNone(wx.rain_end(rain, None, place), "nobody knows where it goes")
        self.assertIsNone(wx.rain_end(rain, (1.0, 0.0), place), "it stands still")
        self.assertIsNone(wx.rain_end(rain, east, (60.5, 90.5)), "it does not rain there")
        self.assertIsNone(wx.rain_end(bytes(max(a, b) for a, b in zip(rain, self.grid(57, 40))), east, place), "the next shower follows: only a pause")
        self.assertIsNone(wx.rain_end(self.grid(57, 108), east, (60.5, 111.5)), "too far from the radar")

    def test_promised_ends_are_checked(self):
        def rows(after):
            return [(NOW, None, {"a": (35, 0, 1, 12)}), *((NOW + 60 * n, None, {"a": (0, after, 5, None)}) for n in (10, 30, 40, 55))]
        self.assertEqual(we.ends_score(rows(None)), {"said": 1, "right": 1})
        self.assertEqual(we.ends_score(rows(0)), {"said": 1, "right": 0})
        self.assertEqual(we.ends_score([(NOW, None, {"a": (35, 0, 1)})]), {"said": 0, "right": 0}, "rows of the older version")
        radar = wx.Radar([self.LCPH], lambda: NOW, ask_wind=lambda: NO_WIND)
        radar.state["PFO"] = {"time": NOW, "points": {"LCPH": {"dbz": 35, "minutes": 0, "nearest_km": 1, "ends_in": 12}}}
        self.assertEqual(radar.place("LCPH")["ends_in"], 12)
        with unittest.mock.patch.object(wx, "TAUGHT", types.SimpleNamespace(get=lambda name: {"ends": {"said": 20, "right": 11}})):
            self.assertIsNone(radar.place("LCPH")["ends_in"], "it was wrong too often")

    def test_file_that_is_not_there_yet(self):
        now, asked = [NOW], []
        name = f"LONGRANGE_PFO_{time.strftime('%Y%m%d%H%M%S', time.gmtime(NOW - 200))}_00.h5"
        radar = wx.Radar([self.LCPH], lambda: now[0], ask_wind=lambda: NO_WIND)

        def take(file):
            asked.append(now[0] - NOW)
            if now[0] < NOW + 100:
                raise OSError("404")
        with unittest.mock.patch.object(radar, "take", take):
            for now[0] in range(NOW, NOW + 1000, 20):
                radar.step(name if now[0] % 100 == 0 else None)
            self.assertEqual(asked, [0, 60, 120], "asked again with pauses, and no more once it is read")
            self.assertEqual(radar.errors["PFO"], 0)

    def test_place(self):
        radar = wx.Radar([self.LCPH], lambda: NOW, ask_wind=lambda: NO_WIND)
        self.assertIsNone(radar.place("LCPH"), "no picture yet")
        with tempfile.TemporaryDirectory() as folder, unittest.mock.patch.object(wx, "DATA_DIR", folder):
            radar.add("PFO", NOW, self.grid(58, 26))
        self.assertEqual(sorted(radar.place("LCPH")), ["dbz", "ends_in", "minutes", "nearest_km", "time"])
        self.assertIsNone(radar.place("moscow"))

    def test_the_other_radar_steps_in(self):
        now, limassol, cape = [NOW], {"id": "limassol", "latitude": 34.68, "longitude": 33.04}, {"id": "rizokarpaso", "latitude": 35.5972, "longitude": 34.3811}
        radar = wx.Radar([limassol, cape], lambda: now[0], ask_wind=lambda: NO_WIND)
        self.assertEqual([list(radar.points[r]) + ["|"] + list(radar.spare[r]) for r in ("PFO", "LCA")], [["limassol", "|"], ["rizokarpaso", "|", "limassol"]])
        with tempfile.TemporaryDirectory() as folder, unittest.mock.patch.object(wx, "DATA_DIR", folder):
            radar.add("LCA", NOW, self.grid(58, 26))
            self.assertEqual(radar.place("limassol")["time"], NOW, "the nearest one has shown nothing yet")
            radar.add("PFO", NOW - 60, self.grid(58, 26))
            self.assertEqual(radar.place("limassol")["time"], NOW - 60, "the nearest one is preferred")
            radar.add("LCA", NOW + 3000, self.grid(58, 26))
            now[0] = NOW + 3000
            self.assertEqual(radar.place("limassol")["time"], NOW + 3000, "the nearest one is silent")

    def test_the_rule_is_learnt(self):
        """The rain comes an hour after a picture that sees it 18 km away and coming."""
        day, rains = 86400, 12
        seen = [(t, t % day in (43200, 45000)) for t in range(0, rains * day, 1800)]
        looks = [(t, 18 if 39600 <= t % day < 43200 else None) for t in range(0, rains * day, 600)]
        far = [(t, 0, 30 if k else None, k) for t, k in looks]
        self.assertEqual(we.radar_rule([(far, seen)]), (0, 15), "the first rule never warned: there is nothing to compare")
        mixed = [(t, d, m, k and (10 if t // day < 10 else 18)) for t, d, m, k in far]
        self.assertEqual(we.radar_rule([(mixed[:5 * 144], seen[:5 * 48])]), (0, 15), "too few rains")
        self.assertEqual(we.radar_rule([(mixed, seen)])[1], 20, "two rains more are caught from 18 km")
        self.assertEqual([wx.radar_expected((10, 15), *x) for x in ((40, 9), (0, 0), (None, 2), (20, 16), (45, 40), (8, 1))], [30, 0, None, 31, 35, 5])

    def test_hills_are_no_rain(self):
        hill, day = self.grid(70, 70, size=2), wx.DAY
        pictures = [(NOW - n * 3600, hill if n % 3 == 0 else bytes(wx.RADAR_SIDE ** 2)) for n in range(60)]
        shower = [(NOW + n, self.grid(20, 20, size=3)) for n in range(6)]
        found = we.ground_echoes(pictures + shower)
        self.assertEqual(found, wx.wet_cells(hill), "the small shower was there on one day only")
        self.assertEqual(we.ground_echoes(pictures[:9]), set(), "too little is known yet")
        self.assertEqual(wx.wet_cells(wx.without(found, hill)), set())
        with tempfile.TemporaryDirectory() as folder, unittest.mock.patch.object(wx, "DATA_DIR", folder):
            now = [NOW - 3 * day]
            with unittest.mock.patch.object(wx, "TAUGHT", wx.Taught()), contextlib.closing(we.open_db()) as db:
                radar = wx.Radar([self.LCPH], lambda: now[0], ask_wind=lambda: NO_WIND)
                for n in range(12):
                    now[0] += 6 * 3600
                    we.learn_radar(db, now[0])
                    radar.add("PFO", now[0], hill)
                self.assertEqual(radar.document()["echoes"]["PFO"], sorted(found))
                self.assertEqual(radar.state["PFO"]["wet_cells"], 0)
                self.assertIsNone(radar.place("LCPH")["nearest_km"])
            self.assertEqual(zlib.decompress(base64.b64decode(list(we.radar_rows("PFO", now[0], ".grids.jsonl.gz"))[-1][1])), hill, "the picture is kept as it came")
            with open(os.path.join(folder, "radar", "echoes.jsonl"), encoding="utf-8") as f:
                self.assertEqual([json.loads(line)["radar"] for line in f], ["PFO"])

    def test_score(self):
        report = [(i * 1800, False) for i in range(8)] + [(8 * 1800, True), (9 * 1800, True)] + [(i * 1800, False) for i in range(10, 40)]
        looks = [(t, None) for t in range(0, 39 * 1800, 600)]
        self.assertEqual(we.radar_score(looks, report)["rains"], 1)
        early = [(t, 30 if t == 12600 else 40 if t == 12000 else None) for t, _ in looks]
        s = we.radar_score(early, report)
        self.assertEqual((s["warnings"], s["right"], s["caught"], s["minutes_ahead"]), (1, 1, 1, 30), "40 minutes is no warning yet")
        wrong = [(t, 30 if 30000 <= t < 33000 else None) for t, _ in looks]
        s = we.radar_score(wrong, report)
        self.assertEqual((s["warnings"], s["right"], s["rains"], s["caught"]), (1, 0, 1, 0), "one warning, however often it is repeated")
        self.assertIsNone(we.radar_score([], report))

    def test_broker(self):
        sent = wx.mqtt_packet(0x30, b"x" * 300)
        self.assertEqual(wx.read_mqtt(BytesIO(sent)), (0x30, b"x" * 300))
        with self.assertRaises(ConnectionError):
            wx.read_mqtt(BytesIO(sent[:50]))

    def test_only_parts_of_the_file_are_asked(self):
        asked = []

        class Part(wx.RemoteFile):
            def fetch(self, start, end):
                asked.append((start, end))
                return bytes(range(256)) * ((end - start) // 256)

        f = Part("https://example.org/x")
        self.assertEqual(f(65530, 10), bytes([250, 251, 252, 253, 254, 255, 0, 1, 2, 3]))
        f(100, 5)
        self.assertEqual(asked, [(0, 131072)])
        with self.assertRaises(ValueError):
            f(0, 50_000_000)



class GaugesOfCyprus(unittest.TestCase):
    PAGE, AT = sample("sample_gauges.xml"), local(2026, 12, 30, 9, 40)

    def test_readings(self):
        found = {r["station"]: r for r in wx.read_gauges(self.PAGE, self.AT + 300)}
        self.assertEqual(found["PAPHOS"], {"station": "PAPHOS", "time": self.AT, "temperature": 17, "humidity": 49, "rain": 0, "wind_speed": 1.7,
                                           "wind_direction": 308, "pressure": None, "snow_depth": None})
        self.assertEqual((found["LCPH"]["pressure"], found["LCPH"]["wind_direction"]), (1019.4, 286), "names with a runway")
        self.assertEqual((found["TROODOS"]["snow_depth"], found["TROODOS"]["pressure"]), (1, None), "pressure of the station level is not comparable")

    def test_odd_values_and_files(self):
        self.assertIsNone(next(r for r in wx.read_gauges(self.PAGE.replace(">17.0<", ">170<"), self.AT) if r["station"] == "PAPHOS")["temperature"])
        for page, now in ((self.PAGE, self.AT - 7200), ("<meteorology/>", self.AT)):
            with self.assertRaises(ValueError):
                wx.read_gauges(page, now)

    def test_summer_time(self):
        self.assertEqual(wx.read_gauges(self.PAGE.replace("2026-12-30", "2026-07-30"), self.AT)[0]["time"], local(2026, 7, 30, 8, 40))

    def test_asked_seldom_and_gently(self):
        now, asked, answers = [self.AT + 300], [], []

        def fetch():
            asked.append(1)
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

        def refused(code):
            return urllib.error.HTTPError("http://x", code, "no", None, None)
        g = wx.Gauges(lambda: now[0], fetch)
        answers += [self.PAGE, self.PAGE, OSError("down"), OSError("down"), refused(403), self.PAGE]
        with redirect_stdout(StringIO()):
            self.assertEqual([g.step() for _ in range(5)], [600, 600, 1200, 2400, 6 * 3600])
        self.assertIsNotNone(g.failing_since)
        self.assertEqual(len(g.document()["readings"]), 3, "the same or not answered: what we have stays")
        now[0] += 4 * 3600
        self.assertEqual((g.step(), g.failing_since, g.document()["readings"]), (600, None, []))

    def test_the_town_now(self):
        now = [self.AT + 300]
        g = wx.Gauges(lambda: now[0], lambda: self.PAGE)
        g.step()
        self.assertEqual(g.now_at("PAPHOS", 15.6)["temperature"], 17)
        self.assertIsNone(g.now_at("PAPHOS", 30), "too far from the forecast: broken")
        self.assertIsNone(g.now_at("ATLANTIS", 15))
        body = json.dumps({"current": {"temperature": 15.6}, "own": None, "official": None, "hourly": []})
        poller = unittest.mock.Mock(place=dict(wx.HOME, id="paphos"), idle=0, sources=[], **{"api.return_value": body, "fresh.return_value": None, "clock.side_effect": lambda: now[0]})
        poller.lock = threading.Lock()
        for gauges, town in ((g, 17), (None, None)):
            places = wx.Places(poller, [{"id": "paphos", "name": "x", "latitude": wx.HOME["latitude"], "longitude": wx.HOME["longitude"], "gauge": "PAPHOS"}], stations=[], gauges=gauges)
            self.assertEqual((json.loads(places.document("paphos"))["town"] or {}).get("temperature"), town)
            self.assertEqual('source="gauges"' in places.silence(), gauges is not None)
        now[0] += 3600
        self.assertIsNone(g.now_at("PAPHOS", 15.6), "an old one is not now")


class GentleRequests(unittest.TestCase):
    """The sources are free: they are not asked in bursts, at the same second or again for what we have."""

    def test_one_after_another(self):
        now, hosts, waits = [100.0], None, []
        hosts = wx.Hosts(lambda: now[0])
        with unittest.mock.patch.object(wx, "GAP", 2), unittest.mock.patch.object(wx, "GAPS", {"open-meteo.com": 0.5}):
            for address in ("a.org", "a.org", "a.org", "b.org", "api.open-meteo.com", "marine-api.open-meteo.com"):
                hosts.turn(address, lambda s, address=address: waits.append((address, s)))
        self.assertEqual([a for a, _ in waits], ["a.org", "a.org", "marine-api.open-meteo.com"], "the first of a service goes at once, its names share the queue")
        self.assertTrue(2 <= waits[0][1] <= 3 and 4 <= waits[1][1] <= 6 and 0.5 <= waits[2][1] <= 0.75)

    def test_not_at_the_same_second(self):
        with unittest.mock.patch.object(wx, "SPREAD", 0.1):
            self.assertTrue(all(0 <= wx.spread(86400) <= 45 and 0 <= wx.spread(60) <= 6 for _ in range(50)))
            self.assertGreater(len({wx.spread(900) for _ in range(10)}), 5)

    def test_an_unchanged_file_is_not_sent_again(self):
        class Answer(BytesIO):
            headers = {"ETag": '"a"', "Last-Modified": "Wed, 30 Dec 2026 07:45:05 GMT"}
        same = urllib.error.HTTPError("http://x", 304, "not modified", None, None)
        with unittest.mock.patch.object(wx, "FILES", {}), unittest.mock.patch.object(wx.urllib.request, "urlopen", side_effect=[Answer(b"x"), same, Answer(b"y"), Answer(b"z")]) as opened:
            self.assertEqual([wx.http_read("http://x/file.xml", "*/*", None, "utf-8") for _ in range(3)], ["x", "x", "y"])
            self.assertEqual([c[0][0].get_header("If-none-match") for c in opened.call_args_list], [None, '"a"', '"a"'])
            wx.http_read("http://x/?q=1", "*/*", None, "utf-8")
            self.assertEqual(list(wx.FILES), ["http://x/file.xml"], "answers to questions are not kept")

    def test_a_refusal_is_respected(self):
        for code, headers, pause in ((403, {}, 3600), (401, {}, 3600), (503, {"Retry-After": "600"}, 600), (429, {}, 120), (503, {}, 0), (404, {}, 0)):
            hosts = wx.Hosts(lambda: 1000.0)
            with unittest.mock.patch.object(wx, "HOSTS", hosts), unittest.mock.patch.object(wx, "http_read", side_effect=urllib.error.HTTPError("http://x", code, "no", headers, None)):
                with self.assertRaises(urllib.error.HTTPError):
                    wx.http_get("http://x.org/a")
            self.assertEqual(hosts.until.get("x.org", 1000) - 1000, pause, code)


class HugeAnswers(unittest.TestCase):
    """A small answer may unpack into gigabytes: it is refused before it fills the memory."""

    def read(self, body, packed=False):
        class Answer(BytesIO):
            headers = {"Content-Encoding": "gzip"} if packed else {}
        with unittest.mock.patch.object(wx.urllib.request, "urlopen", return_value=Answer(body)), unittest.mock.patch.object(wx, "MAX_BODY", 1000):
            return wx.http_read("http://source.test/", "*/*", None, "utf-8")

    def test_usual_answers_are_read(self):
        self.assertEqual(self.read(b"a" * 1000), "a" * 1000)
        self.assertEqual(self.read(gzip.compress(b"a" * 1000), True), "a" * 1000)

    def test_large_ones_are_refused(self):
        for body, packed in ((b"a" * 1001, False), (gzip.compress(b"a" * 100000), True)):
            with self.assertRaises(ValueError):
                self.read(body, packed)


if __name__ == "__main__":
    unittest.main()
