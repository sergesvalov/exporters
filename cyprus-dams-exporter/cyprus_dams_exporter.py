"""Prometheus exporter for Cyprus reservoir (dam) levels.

Data source: the public fragmata.info API (https://fragmata.info/api/v1/reservoirs), which
republishes the Cyprus Water Development Department daily reservoir report.

The report changes only about once a day, so the exporter does not call the API on every scrape:
it refreshes at fixed local times (REFRESH_TIMES, 04:00 and 19:00 Cyprus time by default) and
serves the cached response in between. If a refresh fails, the last good data is still served,
`cyprus_dams_up` drops to 0 and the refresh is retried every RETRY_SECONDS until it succeeds.
"""

import logging
import os
import signal
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests
from prometheus_client import REGISTRY, start_http_server
from prometheus_client.core import GaugeMetricFamily, InfoMetricFamily
from prometheus_client.registry import Collector

__version__ = "1.0.0"

DEFAULT_URL = "https://fragmata.info/api/v1/reservoirs"
DEFAULT_REFRESH_TIMES = "04:00,19:00"
DEFAULT_TIMEZONE = "Asia/Nicosia"
STALE_REPORT_DAYS = 2  # warn when the published report is older than this

logger = logging.getLogger("cyprus_dams_exporter")

_MONTHS = {m: i for i, m in enumerate(
    ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"], start=1)}

# Numeric reservoir fields: (API field, metric suffix, help text, scale)
_GAUGES = [
    ("capacity", "capacity_mcm", "Reservoir capacity, million cubic metres.", 1),
    ("storageMCM", "storage_mcm", "Water currently stored, million cubic metres.", 1),
    ("storagePercent", "storage_ratio", "Water currently stored as a share of capacity (0-1).", 0.01),
    ("lastYearMCM", "storage_last_year_mcm", "Water stored on the same day last year, million cubic metres.", 1),
    ("lastYearPercent", "storage_last_year_ratio", "Water stored on the same day last year as a share of capacity (0-1).", 0.01),
    ("inflowLast24h", "inflow_last_24h_mcm", "Inflow during the last 24 hours, million cubic metres.", 1),
    ("inflowSinceOctober", "inflow_since_october_mcm", "Inflow since 1 October (start of the water year), million cubic metres.", 1),
    ("maxStorageMCM", "max_storage_mcm", "Maximum storage reported by fragmata.info (maxStorageMCM), million cubic metres.", 1),
]


def parse_report_date(value):
    """'04-DEC-2026' -> Unix timestamp of that day at 00:00 UTC, or None."""
    try:
        day, month, year = str(value).strip().split("-")
        return datetime(int(year), _MONTHS[month.upper()[:3]], int(day), tzinfo=timezone.utc).timestamp()
    except (ValueError, KeyError):
        return None


def _number(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number and abs(number) != float("inf") else None


def _split_env(name):
    return {item.strip().lower() for item in os.environ.get(name, "").split(",") if item.strip()}


def parse_refresh_times(value):
    """'04:00, 19:00' -> [(4, 0), (19, 0)], sorted; ValueError on a malformed time."""
    times = set()
    for item in str(value).split(","):
        item = item.strip()
        if not item:
            continue
        hour, _, minute = item.partition(":")
        hour, minute = int(hour), int(minute or 0)
        if not (0 <= hour < 24 and 0 <= minute < 60):
            raise ValueError(f"bad refresh time {item!r}, expected HH:MM")
        times.add((hour, minute))
    if not times:
        raise ValueError("REFRESH_TIMES is empty")
    return sorted(times)


def next_refresh(after, refresh_times, tz):
    """Unix time of the first scheduled refresh strictly after the Unix time `after`."""
    local = datetime.fromtimestamp(after, tz)
    for day in range(3):  # today, tomorrow; a third day only guards against DST gaps
        date = (local + timedelta(days=day)).date()
        for hour, minute in refresh_times:
            ts = datetime(date.year, date.month, date.day, hour, minute, tzinfo=tz).timestamp()
            if ts > after:
                return ts
    raise AssertionError("no refresh time within three days")


class DamsCollector(Collector):
    """Collects reservoir metrics; refreshes the cached API response at the scheduled local times."""

    def __init__(self, url=DEFAULT_URL, timeout=15.0, refresh_times=((4, 0), (19, 0)),
                 tz=DEFAULT_TIMEZONE, retry_seconds=600.0,
                 regions=None, reservoirs=None, fetch=None, clock=time.time):
        self.url = url
        self.timeout = timeout
        self.refresh_times = sorted(refresh_times)
        self.tz = ZoneInfo(tz) if isinstance(tz, str) else tz
        self.retry_seconds = retry_seconds
        self.regions = {r.lower() for r in regions or ()}
        self.reservoirs = {r.lower() for r in reservoirs or ()}
        self._fetch = fetch or self._fetch_http
        self._clock = clock
        self._lock = threading.Lock()
        self._session = requests.Session()
        self._session.headers["User-Agent"] = f"cyprus-dams-exporter/{__version__}"
        self._data = None
        self._fetched_at = None       # time of the last attempt
        self._success_at = None       # time of the last successful refresh
        self._next_at = None          # when the next refresh is due
        self._last_ok = False
        self._last_duration = 0.0

    def _fetch_http(self):
        response = self._session.get(self.url, timeout=self.timeout)
        response.raise_for_status()
        return response.json()

    def schedule_text(self):
        times = ", ".join(f"{h:02d}:{m:02d}" for h, m in self.refresh_times)
        return f"{times} {self.tz.key if hasattr(self.tz, 'key') else self.tz}"

    def _refresh_if_needed(self):
        with self._lock:
            now = self._clock()
            if self._next_at is not None and now < self._next_at:
                return
            started = time.monotonic()
            try:
                data = self._fetch()
                if not isinstance(data, dict) or not isinstance(data.get("reservoirs"), list):
                    raise ValueError("unexpected response: no 'reservoirs' list")
                self._data = data
                self._success_at = now
                self._last_ok = True
                self._next_at = next_refresh(now, self.refresh_times, self.tz)
                self._warn_if_stale(data, now)
                logger.info("Reservoir report %s loaded; next refresh at %s", data.get("reportDate"),
                            datetime.fromtimestamp(self._next_at, self.tz).strftime("%Y-%m-%d %H:%M %Z"))
            except Exception as exc:  # network, HTTP or JSON errors: keep serving the last good data
                self._last_ok = False
                # retry soon, but never later than the next scheduled time
                self._next_at = min(now + self.retry_seconds, next_refresh(now, self.refresh_times, self.tz))
                logger.warning("Failed to refresh reservoir data from %s: %s; retrying in %.0f s",
                               self.url, exc, self._next_at - now)
            finally:
                self._fetched_at = now
                self._last_duration = time.monotonic() - started

    @staticmethod
    def _warn_if_stale(data, now):
        report_ts = parse_report_date(data.get("reportDate"))
        if report_ts is not None and now - report_ts > (STALE_REPORT_DAYS + 1) * 86400:
            logger.warning("Reservoir report %s is %d days old: the source publishes about once a day "
                           "and may have stopped updating", data.get("reportDate"), (now - report_ts) // 86400)

    def _selected(self, reservoir):
        name = str(reservoir.get("name") or "").lower()
        region = str(reservoir.get("region") or "").lower()
        if self.reservoirs and name not in self.reservoirs:
            return False
        if self.regions and region not in self.regions:
            return False
        return bool(name)

    def describe(self):
        # Metrics are generated per scrape; returning nothing keeps registration from fetching data.
        return []

    def collect(self):
        self._refresh_if_needed()
        prefix = "cyprus_dam_"

        up = GaugeMetricFamily("cyprus_dams_up", "1 if the last refresh from the API succeeded, 0 otherwise.")
        up.add_metric([], 1.0 if self._last_ok else 0.0)
        yield up

        duration = GaugeMetricFamily("cyprus_dams_refresh_duration_seconds", "Duration of the last API refresh.")
        duration.add_metric([], self._last_duration)
        yield duration

        if self._success_at is not None:
            success = GaugeMetricFamily("cyprus_dams_last_success_timestamp_seconds",
                                        "Unix time of the last successful API refresh.")
            success.add_metric([], self._success_at)
            yield success

        if self._next_at is not None:
            next_ = GaugeMetricFamily("cyprus_dams_next_refresh_timestamp_seconds",
                                      "Unix time of the next API refresh (scheduled, or a retry after a failure).")
            next_.add_metric([], self._next_at)
            yield next_

        data = self._data
        if not data:
            return

        report_ts = parse_report_date(data.get("reportDate"))
        if report_ts is not None:
            report = GaugeMetricFamily("cyprus_dams_report_timestamp_seconds",
                                       "Date of the published reservoir report (00:00 UTC of that day).")
            report.add_metric([], report_ts)
            yield report

        labels = ["reservoir", "region"]
        families = {suffix: GaugeMetricFamily(prefix + suffix, help_text, labels=labels)
                    for _, suffix, help_text, _ in _GAUGES}
        forecast = InfoMetricFamily(prefix + "forecast", "Restriction forecast published by fragmata.info.",
                                    labels=labels)
        reservoir_count = 0

        for reservoir in data["reservoirs"]:
            if not isinstance(reservoir, dict) or not self._selected(reservoir):
                continue
            reservoir_count += 1
            label_values = [str(reservoir["name"]), str(reservoir.get("region") or "")]
            for field, suffix, _, scale in _GAUGES:
                value = _number(reservoir.get(field))
                if value is not None:
                    families[suffix].add_metric(label_values, round(value * scale, 6))

            fc = reservoir.get("forecast")
            if isinstance(fc, dict):
                forecast.add_metric(label_values, {
                    "cycle_phase": str(fc.get("cyclePhase") or ""),
                    "confidence": str(fc.get("confidence") or ""),
                    "restriction_date": str(fc.get("restrictionDate") or ""),
                    "drought_restriction_date": str(fc.get("droughtRestrictionDate") or ""),
                    "recovery_restriction_date": str(fc.get("recoveryRestrictionDate") or ""),
                    "drain_date": str(reservoir.get("drainDate") or ""),
                })

        count = GaugeMetricFamily("cyprus_dams_reservoirs", "Number of reservoirs exported after filtering.")
        count.add_metric([], reservoir_count)
        yield count
        yield from families.values()
        yield forecast


def main():
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO").upper(),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    port = int(os.environ.get("PORT", "9877"))
    address = os.environ.get("LISTEN_ADDRESS", "0.0.0.0")
    collector = DamsCollector(
        url=os.environ.get("FRAGMATA_URL", DEFAULT_URL),
        timeout=float(os.environ.get("REQUEST_TIMEOUT", "15")),
        refresh_times=parse_refresh_times(os.environ.get("REFRESH_TIMES") or DEFAULT_REFRESH_TIMES),
        tz=os.environ.get("REFRESH_TIMEZONE") or DEFAULT_TIMEZONE,
        retry_seconds=float(os.environ.get("RETRY_SECONDS", "600")),
        regions=_split_env("REGIONS"),
        reservoirs=_split_env("RESERVOIRS"),
    )
    REGISTRY.register(collector)
    start_http_server(port, addr=address)
    logger.info("cyprus-dams-exporter %s listening on %s:%d", __version__, address, port)
    logger.warning("The reservoir report is published about once a day: data is refreshed at %s "
                   "(and on the first scrape), not on every scrape.",
                   collector.schedule_text())

    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    while not stop.wait(1):  # short waits so signals are handled promptly on every platform
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
