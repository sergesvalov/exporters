import json
import os
import sys
import unittest
from datetime import datetime
from zoneinfo import ZoneInfo

from prometheus_client import CollectorRegistry, generate_latest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from cyprus_dams_exporter import (  # noqa: E402
    DamsCollector, next_refresh, parse_refresh_times, parse_report_date)

with open(os.path.join(os.path.dirname(__file__), "sample_reservoirs.json"), encoding="utf-8") as fh:
    SAMPLE = json.load(fh)

NICOSIA = ZoneInfo("Asia/Nicosia")


def local(*args):
    """Unix time of a Cyprus local date and time."""
    return datetime(*args, tzinfo=NICOSIA).timestamp()


class FakeClock:
    def __init__(self, now=None):
        self.now = local(2026, 12, 6, 10, 0) if now is None else now

    def __call__(self):
        return self.now


def scrape(collector):
    registry = CollectorRegistry()
    registry.register(collector)
    return generate_latest(registry).decode()


def value(text, line_prefix):
    for line in text.splitlines():
        if line.startswith(line_prefix + " "):
            return float(line.rsplit(" ", 1)[1])
    raise AssertionError(f"{line_prefix} not found in:\n{text}")


class ExporterTest(unittest.TestCase):
    def test_metrics_from_sample(self):
        text = scrape(DamsCollector(fetch=lambda: SAMPLE))
        self.assertEqual(value(text, "cyprus_dams_up"), 1)
        self.assertEqual(value(text, "cyprus_dams_reservoirs"), 4)
        self.assertEqual(value(text, 'cyprus_dam_storage_mcm{region="Paphos",reservoir="Asprokremmos"}'), 18.077)
        self.assertAlmostEqual(value(text, 'cyprus_dam_storage_ratio{region="Paphos",reservoir="Asprokremmos"}'), 0.345)
        self.assertIn('cyprus_dam_forecast_info{', text)
        self.assertIn('cycle_phase="declining"', text)
        self.assertEqual(value(text, "cyprus_dams_report_timestamp_seconds"), parse_report_date(SAMPLE["reportDate"]))

    def test_region_and_reservoir_filters(self):
        text = scrape(DamsCollector(fetch=lambda: SAMPLE, regions={"paphos"}))
        self.assertEqual(value(text, "cyprus_dams_reservoirs"), 3)
        self.assertNotIn('reservoir="Kouris"', text)
        text = scrape(DamsCollector(fetch=lambda: SAMPLE, reservoirs={"kouris"}))
        self.assertEqual(value(text, "cyprus_dams_reservoirs"), 1)

    def test_refresh_only_at_scheduled_times(self):
        clock = FakeClock(local(2026, 12, 6, 10, 0))
        calls = []

        def fetch():
            calls.append(clock.now)
            return SAMPLE

        collector = DamsCollector(fetch=fetch, refresh_times=[(4, 0), (19, 0)], tz=NICOSIA, clock=clock)
        with self.assertLogs("cyprus_dams_exporter", "INFO"):
            text = scrape(collector)  # the first scrape always loads data
        self.assertEqual(value(text, "cyprus_dams_next_refresh_timestamp_seconds"), local(2026, 12, 6, 19, 0))

        clock.now = local(2026, 12, 6, 18, 59)
        scrape(collector)
        self.assertEqual(len(calls), 1, "no API call between the scheduled times")

        clock.now = local(2026, 12, 6, 19, 5)
        with self.assertLogs("cyprus_dams_exporter", "INFO"):
            text = scrape(collector)
        self.assertEqual(len(calls), 2)
        self.assertEqual(value(text, "cyprus_dams_next_refresh_timestamp_seconds"), local(2026, 12, 7, 4, 0))

    def test_stale_data_on_failure_and_retry(self):
        clock = FakeClock(local(2026, 12, 6, 10, 0))
        calls = []

        def fetch():
            calls.append(clock.now)
            if len(calls) == 2:
                raise ConnectionError("API down")
            return SAMPLE

        collector = DamsCollector(fetch=fetch, refresh_times=[(19, 0)], tz=NICOSIA, retry_seconds=600, clock=clock)
        with self.assertLogs("cyprus_dams_exporter", "INFO"):
            scrape(collector)

        clock.now = local(2026, 12, 6, 19, 0)
        with self.assertLogs("cyprus_dams_exporter", "WARNING") as logs:
            text = scrape(collector)
        self.assertIn("API down", logs.output[0])
        self.assertEqual(value(text, "cyprus_dams_up"), 0)
        self.assertEqual(value(text, "cyprus_dams_last_success_timestamp_seconds"), local(2026, 12, 6, 10, 0))
        self.assertIn('reservoir="Kouris"', text, "last good data is still served")
        self.assertEqual(value(text, "cyprus_dams_next_refresh_timestamp_seconds"), local(2026, 12, 6, 19, 10))

        clock.now = local(2026, 12, 6, 19, 10)
        with self.assertLogs("cyprus_dams_exporter", "INFO"):
            text = scrape(collector)
        self.assertEqual(len(calls), 3, "a failed refresh is retried after retry_seconds")
        self.assertEqual(value(text, "cyprus_dams_up"), 1)

    def test_warning_on_old_report(self):
        clock = FakeClock(local(2026, 12, 10, 4, 0))  # the sample report is from 4 December
        with self.assertLogs("cyprus_dams_exporter", "WARNING") as logs:
            scrape(DamsCollector(fetch=lambda: SAMPLE, tz=NICOSIA, clock=clock))
        self.assertTrue(any("days old" in line for line in logs.output), logs.output)

    def test_refresh_schedule_helpers(self):
        self.assertEqual(parse_refresh_times(" 19:00, 04:00,4:00 "), [(4, 0), (19, 0)])
        for bad in ("", "25:00", "noon"):
            with self.assertRaises(ValueError):
                parse_refresh_times(bad)
        # DST change in Cyprus on 2026-10-25: 04:00 local is still found, in UTC+2.
        self.assertEqual(next_refresh(local(2026, 10, 24, 20, 0), [(4, 0)], NICOSIA), local(2026, 10, 25, 4, 0))

    def test_bad_values_are_skipped(self):
        data = {"reportDate": "garbage", "reservoirs": [
            {"name": "Test", "region": "X", "storageMCM": None, "capacity": "NaN", "inflowLast24h": "0.5"},
        ]}
        text = scrape(DamsCollector(fetch=lambda: data))
        self.assertNotIn("cyprus_dam_storage_mcm{", text)
        self.assertNotIn("cyprus_dam_capacity_mcm{", text)
        self.assertEqual(value(text, 'cyprus_dam_inflow_last_24h_mcm{region="X",reservoir="Test"}'), 0.5)
        self.assertNotIn("cyprus_dams_report_timestamp_seconds", text)

    def test_unexpected_payload_means_down(self):
        text = scrape(DamsCollector(fetch=lambda: {"error": "maintenance"}))
        self.assertEqual(value(text, "cyprus_dams_up"), 0)
        self.assertNotIn("cyprus_dam_storage_mcm", text)

    def test_parse_report_date(self):
        self.assertEqual(parse_report_date("04-DEC-2026"), 1796342400.0)
        self.assertIsNone(parse_report_date("Unknown date"))


if __name__ == "__main__":
    unittest.main()
