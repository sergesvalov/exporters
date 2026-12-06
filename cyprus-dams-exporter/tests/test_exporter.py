import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from datetime import datetime
from http.server import ThreadingHTTPServer
from io import StringIO
from zoneinfo import ZoneInfo

# The module reads its settings at import: start from a clean environment.
for _name in ("CONFIG_FILE", "PORT", "LISTEN_ADDRESS", "FRAGMATA_URL", "REQUEST_TIMEOUT", "REFRESH_TIMES",
              "REFRESH_TIMEZONE", "RETRY_SECONDS", "REGIONS", "RESERVOIRS"):
    os.environ.pop(_name, None)

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import cyprus_dams_exporter as dx  # noqa: E402

with open(os.path.join(os.path.dirname(__file__), "sample_reservoirs.json"), encoding="utf-8") as fh:
    SAMPLE = json.load(fh)

NICOSIA = ZoneInfo("Asia/Nicosia")


def local(*args):
    """Unix time of a Cyprus local date and time."""
    return datetime(*args, tzinfo=NICOSIA).timestamp()


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


def value(text, series):
    for line in text.splitlines():
        if line.startswith(series + " "):
            return float(line.rsplit(" ", 1)[1])
    raise AssertionError(f"{series} not found in:\n{text}")


def make(fetch, now=None, **kwargs):
    kwargs.setdefault("tz", NICOSIA)
    return dx.Refresher(fetch=fetch, clock=Clock(local(2026, 12, 6, 10, 0) if now is None else now), **kwargs)


def refreshed(refresher):
    with redirect_stdout(StringIO()) as out:
        refresher.refresh()
    return out.getvalue()


class MetricsTest(unittest.TestCase):
    def test_metrics_from_sample(self):
        r = make(lambda: SAMPLE)
        refreshed(r)
        text, ok = r.metrics()
        self.assertTrue(ok)
        self.assertEqual(value(text, "cyprus_dams_up"), 1)
        self.assertEqual(value(text, "cyprus_dams_reservoirs"), 4)
        self.assertEqual(value(text, 'cyprus_dam_storage_mcm{reservoir="Asprokremmos",region="Paphos"}'), 18.077)
        self.assertAlmostEqual(value(text, 'cyprus_dam_storage_ratio{reservoir="Asprokremmos",region="Paphos"}'),
                               0.345)
        self.assertIn('cycle_phase="declining"', text)
        self.assertEqual(value(text, "cyprus_dams_report_timestamp_seconds"),
                         dx.parse_report_date(SAMPLE["reportDate"]))
        types = [line.split()[2] for line in text.splitlines() if line.startswith("# TYPE")]
        self.assertEqual(len(types), len(set(types)), "HELP/TYPE once per metric")

    def test_region_and_reservoir_filters(self):
        r = make(lambda: SAMPLE, regions=["paphos"])
        refreshed(r)
        text = r.metrics()[0]
        self.assertEqual(value(text, "cyprus_dams_reservoirs"), 3)
        self.assertNotIn('reservoir="Kouris"', text)
        r = make(lambda: SAMPLE, reservoirs=["KOURIS"])
        refreshed(r)
        self.assertEqual(value(r.metrics()[0], "cyprus_dams_reservoirs"), 1)

    def test_bad_values_are_skipped(self):
        data = {"reportDate": "garbage", "reservoirs": [
            {"name": "Test", "region": "X", "storageMCM": None, "capacity": "NaN", "inflowLast24h": "0.5"},
        ]}
        text = dx.build(data).render()
        self.assertNotIn("cyprus_dam_storage_mcm{", text)
        self.assertNotIn("cyprus_dam_capacity_mcm{", text)
        self.assertEqual(value(text, 'cyprus_dam_inflow_last_24h_mcm{reservoir="Test",region="X"}'), 0.5)
        self.assertNotIn("cyprus_dams_report_timestamp_seconds", text)

    def test_label_escaping(self):
        text = dx.build({"reservoirs": [{"name": 'A "b"\\c', "region": "R", "capacity": 1}]}).render()
        self.assertIn('reservoir="A \\"b\\"\\\\c"', text)


class ScheduleTest(unittest.TestCase):
    def test_schedule_after_success(self):
        r = make(lambda: SAMPLE, refresh_times="04:00,19:00")
        refreshed(r)
        self.assertEqual(r.next_at, local(2026, 12, 6, 19, 0))
        r.clock.now = local(2026, 12, 6, 19, 5)
        refreshed(r)
        self.assertEqual(value(r.metrics()[0], "cyprus_dams_next_refresh_timestamp_seconds"),
                         local(2026, 12, 7, 4, 0))

    def test_stale_data_on_failure_and_retry(self):
        calls = []

        def fetch():
            calls.append(1)
            if len(calls) == 2:
                raise ConnectionError("API down")
            return SAMPLE

        r = make(fetch, refresh_times="19:00", retry_seconds=600)
        refreshed(r)
        r.clock.now = local(2026, 12, 6, 19, 0)
        self.assertIn("API down", refreshed(r))
        text, ok = r.metrics()
        self.assertFalse(ok)
        self.assertEqual(value(text, "cyprus_dams_up"), 0)
        self.assertEqual(value(text, "cyprus_dams_refresh_errors_total"), 1)
        self.assertEqual(value(text, "cyprus_dams_last_success_timestamp_seconds"), local(2026, 12, 6, 10, 0))
        self.assertIn('reservoir="Kouris"', text, "last good data is still served")
        self.assertEqual(r.next_at, local(2026, 12, 6, 19, 10))
        r.clock.now = r.next_at
        refreshed(r)
        self.assertTrue(r.metrics()[1])

    def test_retry_never_later_than_schedule(self):
        r = make(lambda: {"error": "maintenance"}, local(2026, 12, 6, 18, 55), refresh_times="19:00",
                 retry_seconds=600)
        refreshed(r)
        self.assertEqual(r.next_at, local(2026, 12, 6, 19, 0))
        text = r.metrics()[0]
        self.assertEqual(value(text, "cyprus_dams_up"), 0)
        self.assertNotIn("cyprus_dam_storage_mcm", text)

    def test_warning_on_old_report(self):
        r = make(lambda: SAMPLE, local(2026, 12, 10, 4, 0))  # the sample report is from 4 December
        self.assertIn("days old", refreshed(r))

    def test_helpers(self):
        self.assertEqual(dx.parse_refresh_times(" 19:00, 04:00,4:00 "), [(4, 0), (19, 0)])
        self.assertEqual(dx.parse_refresh_times(["19:00", "4:00"]), [(4, 0), (19, 0)])
        for bad in ("", "25:00", "noon", []):
            with self.assertRaises(ValueError):
                dx.parse_refresh_times(bad)
        # DST change in Cyprus on 2026-10-25: 04:00 local is still found, in UTC+2.
        self.assertEqual(dx.next_refresh(local(2026, 10, 24, 20, 0), [(4, 0)], NICOSIA), local(2026, 10, 25, 4, 0))
        self.assertEqual(dx.parse_report_date("04-DEC-2026"), 1796342400.0)
        self.assertIsNone(dx.parse_report_date("Unknown date"))


class SettingsTest(unittest.TestCase):
    def test_environment_wins_over_config_file(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as f:
            json.dump({"port": 1234, "regions": ["Paphos"], "refresh_times": ["05:00"]}, f)
        try:
            saved = dx.CONFIG
            dx.CONFIG = dx.load_config(f.name)
            os.environ["PORT"] = "4321"
            self.assertEqual(dx.setting("PORT", "port", 9877), "4321")
            self.assertEqual(dx.as_list(dx.setting("REGIONS", "regions", [])), ["Paphos"])
            self.assertEqual(dx.parse_refresh_times(dx.setting("REFRESH_TIMES", "refresh_times", "")), [(5, 0)])
        finally:
            os.environ.pop("PORT", None)
            dx.CONFIG = saved
            os.unlink(f.name)


class HttpTest(unittest.TestCase):
    def test_metrics_and_health_endpoints(self):
        r = make(lambda: SAMPLE)
        server = ThreadingHTTPServer(("127.0.0.1", 0), dx.make_handler(r))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            with self.assertRaises(urllib.error.HTTPError) as err:
                urllib.request.urlopen(base + "/health", timeout=5)
            self.assertEqual(err.exception.code, 503)
            refreshed(r)
            with urllib.request.urlopen(base + "/health", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
            with urllib.request.urlopen(base + "/metrics", timeout=5) as resp:
                self.assertIn("cyprus_dam_storage_mcm", resp.read().decode())
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
