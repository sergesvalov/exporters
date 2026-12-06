#!/usr/bin/env python3
"""Prometheus exporter for Cyprus reservoir (dam) levels, read-only.

Data source: the public fragmata.info API (https://fragmata.info/api/v1/reservoirs), which
republishes the daily reservoir report of the Cyprus Water Development Department. Only the
standard library: the image is plain python:alpine.

The report changes only about once a day, so the exporter does not call the API on every scrape:
it loads the report at start and then at fixed local times (REFRESH_TIMES, 04:00 and 19:00 Cyprus
time by default), and serves the last snapshot on /metrics in between. If a refresh fails, the last
good data is still served, cyprus_dams_up drops to 0 and the refresh is retried every RETRY_SECONDS,
never later than the next scheduled time. /health answers 200 while the last refresh succeeded.

Settings: environment variables (see README.md): PORT (9877), LISTEN_ADDRESS, FRAGMATA_URL,
REQUEST_TIMEOUT (15), REFRESH_TIMES ("04:00,19:00"), REFRESH_TIMEZONE ("Asia/Nicosia"),
RETRY_SECONDS (600), REGIONS and RESERVOIRS (comma-separated, case-insensitive; empty = all). Each
may also come from a JSON file named by CONFIG_FILE (keys in lower case: port, refresh_times as a
list, ...); the environment wins.
"""
import json
import math
import os
import threading
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from zoneinfo import ZoneInfo

__version__ = "2.0.0"

DEFAULT_URL = "https://fragmata.info/api/v1/reservoirs"
STALE_REPORT_DAYS = 2  # warn when the published report is older than this


def load_config(path):
    if not path:
        return {}
    with open(path, encoding="utf-8") as f:
        return json.load(f)


CONFIG = load_config(os.environ.get("CONFIG_FILE"))


def setting(env, key, default):
    """Environment variable first, then the JSON config file, then the default."""
    value = os.environ.get(env)
    if value is not None and value.strip():
        return value.strip()
    value = CONFIG.get(key)
    return default if value is None else value


def as_list(value):
    """'a, b' or ['a', 'b'] -> ['a', 'b']."""
    items = value.split(",") if isinstance(value, str) else (value or [])
    return [str(i).strip() for i in items if str(i).strip()]


PORT = int(setting("PORT", "port", 9877))
LISTEN_ADDRESS = setting("LISTEN_ADDRESS", "listen_address", "0.0.0.0")
FRAGMATA_URL = setting("FRAGMATA_URL", "fragmata_url", "") or DEFAULT_URL
REQUEST_TIMEOUT = float(setting("REQUEST_TIMEOUT", "request_timeout", 15))
REFRESH_TIMES = setting("REFRESH_TIMES", "refresh_times", "") or "04:00,19:00"
REFRESH_TIMEZONE = setting("REFRESH_TIMEZONE", "refresh_timezone", "") or "Asia/Nicosia"
RETRY_SECONDS = max(60.0, float(setting("RETRY_SECONDS", "retry_seconds", 600)))
REGIONS = as_list(setting("REGIONS", "regions", []))
RESERVOIRS = as_list(setting("RESERVOIRS", "reservoirs", []))

_MONTHS = {m: i for i, m in enumerate(
    ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"], start=1)}

# Numeric reservoir fields: (API field, metric suffix, help text, scale)
GAUGES = [
    ("capacity", "capacity_mcm", "Reservoir capacity, million cubic metres.", 1),
    ("storageMCM", "storage_mcm", "Water currently stored, million cubic metres.", 1),
    ("storagePercent", "storage_ratio", "Water currently stored as a share of capacity (0-1).", 0.01),
    ("lastYearMCM", "storage_last_year_mcm", "Water stored on the same day last year, million cubic metres.", 1),
    ("lastYearPercent", "storage_last_year_ratio",
     "Water stored on the same day last year as a share of capacity (0-1).", 0.01),
    ("inflowLast24h", "inflow_last_24h_mcm", "Inflow during the last 24 hours, million cubic metres.", 1),
    ("inflowSinceOctober", "inflow_since_october_mcm",
     "Inflow since 1 October (start of the water year), million cubic metres.", 1),
    ("maxStorageMCM", "max_storage_mcm",
     "Maximum storage reported by fragmata.info (maxStorageMCM), million cubic metres.", 1),
]


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


def parse_report_date(value):
    """'04-DEC-2026' -> Unix timestamp of that day at 00:00 UTC, or None."""
    try:
        day, month, year = str(value).strip().split("-")
        return datetime(int(year), _MONTHS[month.upper()[:3]], int(day), tzinfo=timezone.utc).timestamp()
    except (ValueError, KeyError):
        return None


def number(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def parse_refresh_times(value):
    """'04:00, 19:00' or ['04:00', '19:00'] -> [(4, 0), (19, 0)], sorted; ValueError if malformed."""
    times = set()
    for item in as_list(value):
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


def esc(v):
    return str(v).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


class Metrics:
    def __init__(self):
        self.lines, self.meta, self.seen = [], {}, set()

    def add(self, name, value, labels=None, help_="", type_="gauge"):
        if value is None:
            return
        self.meta.setdefault(name, (help_, type_))
        lab = ",".join(f'{k}="{esc(v)}"' for k, v in (labels or {}).items())
        if (name, lab) in self.seen:
            return  # a duplicate series would make Prometheus reject the whole scrape
        self.seen.add((name, lab))
        v = float(value)
        text = str(int(v)) if v.is_integer() else repr(v)
        self.lines.append((name, f"{name}{{{lab}}} {text}" if lab else f"{name} {text}"))

    def render(self):
        out, seen = [], set()
        for name, line in sorted(self.lines, key=lambda x: x[0]):
            if name not in seen:
                seen.add(name)
                h, t = self.meta[name]
                out += [f"# HELP {name} {h}", f"# TYPE {name} {t}"]
            out.append(line)
        return "\n".join(out) + "\n" if out else ""


def selected(reservoir, regions, reservoirs):
    name = str(reservoir.get("name") or "").lower()
    region = str(reservoir.get("region") or "").lower()
    if reservoirs and name not in reservoirs:
        return False
    if regions and region not in regions:
        return False
    return bool(name)


def build(data, regions=(), reservoirs=()):
    """API response -> Metrics with the per-reservoir series (filtered by region / reservoir name)."""
    m = Metrics()
    m.add("cyprus_dams_report_timestamp_seconds", parse_report_date(data.get("reportDate")), None,
          "Date of the published reservoir report (00:00 UTC of that day).")
    regions = {r.lower() for r in regions}
    reservoirs = {r.lower() for r in reservoirs}
    count = 0
    for r in data["reservoirs"]:
        if not isinstance(r, dict) or not selected(r, regions, reservoirs):
            continue
        count += 1
        labels = {"reservoir": str(r["name"]), "region": str(r.get("region") or "")}
        for field, suffix, help_, scale in GAUGES:
            v = number(r.get(field))
            m.add("cyprus_dam_" + suffix, None if v is None else round(v * scale, 6), labels, help_)
        fc = r.get("forecast")
        if isinstance(fc, dict):
            m.add("cyprus_dam_forecast_info", 1, dict(labels, **{
                "cycle_phase": str(fc.get("cyclePhase") or ""),
                "confidence": str(fc.get("confidence") or ""),
                "restriction_date": str(fc.get("restrictionDate") or ""),
                "drought_restriction_date": str(fc.get("droughtRestrictionDate") or ""),
                "recovery_restriction_date": str(fc.get("recoveryRestrictionDate") or ""),
                "drain_date": str(r.get("drainDate") or ""),
            }), "Restriction forecast published by fragmata.info.")
    m.add("cyprus_dams_reservoirs", count, None, "Number of reservoirs exported after filtering.")
    return m


class Refresher:
    """Loads the report at start and at the scheduled local times; keeps the last good snapshot."""

    def __init__(self, url=FRAGMATA_URL, timeout=REQUEST_TIMEOUT, refresh_times=REFRESH_TIMES,
                 tz=REFRESH_TIMEZONE, retry_seconds=RETRY_SECONDS, regions=REGIONS, reservoirs=RESERVOIRS,
                 fetch=None, clock=time.time):
        self.url = url
        self.timeout = timeout
        self.refresh_times = parse_refresh_times(refresh_times)
        self.tz = ZoneInfo(tz) if isinstance(tz, str) else tz
        self.retry_seconds = retry_seconds
        self.regions = list(regions or [])
        self.reservoirs = list(reservoirs or [])
        self.fetch = fetch or self._fetch_http
        self.clock = clock
        self.lock = threading.Lock()
        self.snapshot = ""
        self.last_ok = False
        self.success_at = None
        self.next_at = None
        self.errors = 0
        self.duration = 0.0

    def _fetch_http(self):
        req = urllib.request.Request(self.url, headers={"User-Agent": f"cyprus-dams-exporter/{__version__}",
                                                        "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def schedule_text(self):
        return ", ".join(f"{h:02d}:{m:02d}" for h, m in self.refresh_times) + f" {self.tz}"

    def refresh(self):
        now = self.clock()
        started = time.monotonic()
        try:
            data = self.fetch()
            if not isinstance(data, dict) or not isinstance(data.get("reservoirs"), list):
                raise ValueError("unexpected response: no 'reservoirs' list")
            body = build(data, self.regions, self.reservoirs).render()
            nxt = next_refresh(now, self.refresh_times, self.tz)
            with self.lock:
                self.snapshot, self.last_ok, self.success_at, self.next_at = body, True, now, nxt
            log(f"report {data.get('reportDate')} loaded; next refresh at "
                f"{datetime.fromtimestamp(nxt, self.tz):%Y-%m-%d %H:%M %Z}")
            report_ts = parse_report_date(data.get("reportDate"))
            if report_ts is not None and now - report_ts > (STALE_REPORT_DAYS + 1) * 86400:
                log(f"WARNING: report {data.get('reportDate')} is {int((now - report_ts) // 86400)} days old: "
                    "the source publishes about once a day and may have stopped updating")
        except Exception as e:  # network, HTTP or JSON errors: keep serving the last good data
            nxt = min(now + self.retry_seconds, next_refresh(now, self.refresh_times, self.tz))
            with self.lock:
                self.last_ok, self.next_at = False, nxt
                self.errors += 1
            log(f"refresh from {self.url} failed: {type(e).__name__}: {e}; retrying in {nxt - now:.0f} s")
        finally:
            self.duration = time.monotonic() - started

    def run(self):
        while True:
            self.refresh()
            # short sleeps, so a clock jump (NTP, suspend) does not postpone the refresh by hours
            while self.clock() < self.next_at:
                time.sleep(min(60.0, max(1.0, self.next_at - self.clock())))

    def metrics(self):
        """(/metrics body, healthy)."""
        m = Metrics()
        with self.lock:
            m.add("cyprus_dams_up", 1 if self.last_ok else 0, None,
                  "1 if the last refresh from the API succeeded, 0 otherwise.")
            m.add("cyprus_dams_refresh_duration_seconds", round(self.duration, 3), None,
                  "Duration of the last API refresh.")
            m.add("cyprus_dams_refresh_errors_total", self.errors, None, "Failed API refreshes since start.",
                  "counter")
            m.add("cyprus_dams_last_success_timestamp_seconds",
                  None if self.success_at is None else round(self.success_at), None,
                  "Unix time of the last successful API refresh.")
            m.add("cyprus_dams_next_refresh_timestamp_seconds",
                  None if self.next_at is None else round(self.next_at), None,
                  "Unix time of the next API refresh (scheduled, or a retry after a failure).")
            return m.render() + self.snapshot, self.last_ok


def make_handler(refresher):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.startswith("/metrics"):
                self._send(200, refresher.metrics()[0], "text/plain; version=0.0.4; charset=utf-8")
            elif self.path.startswith("/health"):
                ok = refresher.metrics()[1]
                self._send(200 if ok else 503, "ok\n" if ok else "last refresh failed\n", "text/plain")
            else:
                self._send(404, "see /metrics\n", "text/plain")

        def _send(self, code, body, ctype):
            data = body.encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    return Handler


def main():
    refresher = Refresher()
    log(f"cyprus dams exporter {__version__}: {refresher.url}, regions {refresher.regions or 'all'}, "
        f"reservoirs {refresher.reservoirs or 'all'}, listening on {LISTEN_ADDRESS}:{PORT}")
    log(f"the reservoir report is published about once a day: refreshed at start and at "
        f"{refresher.schedule_text()}, not on every scrape")
    threading.Thread(target=refresher.run, daemon=True).start()
    ThreadingHTTPServer((LISTEN_ADDRESS, PORT), make_handler(refresher)).serve_forever()


if __name__ == "__main__":
    main()
