import json
import os
import sys
import threading
import time
import unittest
import unittest.mock
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from io import StringIO

# The module reads its settings at import: start from a clean environment.
for _name in list(os.environ):
    if _name in ("CONFIG_FILE", "PORT", "LISTEN_ADDRESS", "LOCATION_NAME", "LATITUDE", "LONGITUDE", "TIMEZONE",
                 "METAR_STATION", "WMO_CITY_ID", "METEOALARM_COUNTRY", "METEOALARM_AREAS", "AIR_QUALITY") \
            or _name.endswith("_SECONDS"):
        os.environ.pop(_name, None)

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import weather_exporter as wx  # noqa: E402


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
        clock[0] += 600  # metar every 600 s, forecast every 900 s
        poller.poll_due()
        self.assertEqual(calls, ["forecast", "metar", "metar"])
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
        clock[0] += 600
        with redirect_stdout(StringIO()) as out:
            poller.poll_due()
        self.assertIn("metar down", out.getvalue())
        text = poller.metrics()[0]
        self.assertEqual(value(text, "weather_source_up", source="metar"), 0)
        self.assertEqual(value(text, "weather_source_errors_total", source="metar"), 1)
        self.assertIn('source="station"', text, "last good data is kept for a while")
        clock[0] += 3 * 600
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
        self.assertEqual(set(wx.sources(place, warnings=False)), {"forecast", "air_quality", "air_global", "metar"})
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
        with unittest.mock.patch.object(wx, "http_get", lambda url, accept: calls.append(url) or "page"):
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

    def test_warnings_request_accepts_any_type(self):
        seen = []
        with unittest.mock.patch.object(wx, "http_get", lambda url, accept="": seen.append((url, accept)) or WARNINGS):
            wx.sources()["warnings"][0]()
        self.assertTrue(seen[0][0].endswith("meteoalarm-legacy-atom-cyprus"))
        self.assertIn("*/*", seen[0][1], "MeteoAlarm answers 406 to atom+xml alone")

    def test_source_urls(self):
        self.assertIn("wind_speed_unit=ms", wx.forecast_url())
        self.assertIn("relative_humidity_2m", wx.forecast_url().split("hourly=")[1].split("&")[0])
        self.assertIn("latitude=34.7754", wx.forecast_url())
        self.assertEqual(set(wx.sources()), {"forecast", "air_quality", "air_global", "metar", "official", "warnings"})
        self.assertEqual([wx.optional(v) for v in ("off", "None", "-", "LCPH", "")], ["", "", "", "LCPH", ""])


if __name__ == "__main__":
    unittest.main()
