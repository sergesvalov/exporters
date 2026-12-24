import json
import os
import sys
import threading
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
        return fh.read() if name.endswith(".xml") else json.load(fh)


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
        self.assertIn("latitude=34.7754", wx.forecast_url())
        self.assertEqual(set(wx.sources()), {"forecast", "air_quality", "metar", "official", "warnings"})
        self.assertEqual([wx.optional(v) for v in ("off", "None", "-", "LCPH", "")], ["", "", "", "LCPH", ""])


if __name__ == "__main__":
    unittest.main()
