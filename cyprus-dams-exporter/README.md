# Cyprus dams exporter

Prometheus exporter for the water levels of Cyprus reservoirs (dams): storage, capacity,
fill ratio, inflow and the same day last year, for all 21 reservoirs or a chosen subset.

Data comes from the public [fragmata.info](https://fragmata.info) API
(`https://fragmata.info/api/v1/reservoirs`), which republishes the daily reservoir report of the
Cyprus Water Development Department.

> **The data changes only about once a day.** The exporter therefore does not call the API on
> every scrape: it loads the report on the first scrape and then refreshes it at 04:00 and 19:00
> Cyprus time (`REFRESH_TIMES`). Between those times Prometheus keeps getting the same values; this
> is expected, not a stuck exporter. The exporter logs this at startup, and logs a warning when the
> published report is more than two days old.

## Run

With Docker Compose:

```sh
docker compose up -d --build
curl -s localhost:9877/metrics | grep cyprus_
```

With Docker:

```sh
docker build -t cyprus-dams-exporter .
docker run -d --name cyprus-dams-exporter -p 9877:9877 -e REGIONS=Paphos cyprus-dams-exporter
```

Without Docker (Python 3.10+):

```sh
pip install -r requirements.txt
python cyprus_dams_exporter.py
```

The image is built from `python:3.12-slim`, so it also runs on ARM boards such as a Raspberry Pi.

## Configuration

All settings are environment variables.

| Variable | Default | Meaning |
|----------|---------|---------|
| `PORT` | `9877` | Port of the `/metrics` endpoint. |
| `LISTEN_ADDRESS` | `0.0.0.0` | Address to listen on. |
| `REGIONS` | empty (all) | Comma-separated regions to export, case-insensitive: `Paphos`, `Southern Conveyor`, `Nicosia`, `Chrysochou`, `Recharge/Other`. |
| `RESERVOIRS` | empty (all) | Comma-separated reservoir names to export, case-insensitive, for example `Kouris,Asprokremmos`. Combined with `REGIONS` when both are set. |
| `REFRESH_TIMES` | `04:00,19:00` | Local times (`HH:MM`, comma-separated) at which the data is refreshed. |
| `REFRESH_TIMEZONE` | `Asia/Nicosia` | Time zone of `REFRESH_TIMES`. |
| `RETRY_SECONDS` | `600` | After a failed refresh, retry this often until it succeeds. |
| `REQUEST_TIMEOUT` | `15` | API request timeout, seconds. |
| `FRAGMATA_URL` | `https://fragmata.info/api/v1/reservoirs` | API endpoint. |
| `LOG_LEVEL` | `INFO` | Python log level. |

The refresh runs on the first scrape after a scheduled time, so with the usual scrape interval
it happens within a few minutes of it; however often Prometheus scrapes, the API is called only
then. If a refresh fails, the exporter keeps serving the last good data, sets `cyprus_dams_up`
to 0 and retries every `RETRY_SECONDS`, so graphs have no gaps during API outages and alerts can
still fire.

## Metrics

Per-reservoir metrics have the labels `reservoir` (for example `Kouris`) and `region`.
Volumes are in million cubic metres (MCM); ratios are 0–1.

| Metric | Meaning |
|--------|---------|
| `cyprus_dam_capacity_mcm` | Reservoir capacity. |
| `cyprus_dam_storage_mcm` | Water currently stored. |
| `cyprus_dam_storage_ratio` | Water currently stored as a share of capacity. |
| `cyprus_dam_storage_last_year_mcm` | Storage on the same day last year. |
| `cyprus_dam_storage_last_year_ratio` | Storage on the same day last year as a share of capacity. |
| `cyprus_dam_inflow_last_24h_mcm` | Inflow during the last 24 hours. |
| `cyprus_dam_inflow_since_october_mcm` | Inflow since 1 October, the start of the water year. |
| `cyprus_dam_max_storage_mcm` | Maximum storage as reported by fragmata.info (`maxStorageMCM`). |
| `cyprus_dam_forecast_info` | Always 1; the labels carry the fragmata.info restriction forecast: `cycle_phase`, `confidence`, `restriction_date`, `drought_restriction_date`, `recovery_restriction_date`, `drain_date`. |

Exporter metrics:

| Metric | Meaning |
|--------|---------|
| `cyprus_dams_up` | 1 if the last API refresh succeeded, 0 otherwise. |
| `cyprus_dams_last_success_timestamp_seconds` | Unix time of the last successful refresh. |
| `cyprus_dams_refresh_duration_seconds` | Duration of the last refresh. |
| `cyprus_dams_next_refresh_timestamp_seconds` | Unix time of the next refresh (scheduled, or a retry after a failure). |
| `cyprus_dams_report_timestamp_seconds` | Date of the published report (00:00 UTC of that day). |
| `cyprus_dams_reservoirs` | Number of reservoirs exported after filtering. |

## Prometheus

The data changes about once a day, so a long scrape interval is enough:

```yaml
scrape_configs:
  - job_name: cyprus-dams
    scrape_interval: 5m
    static_configs:
      - targets: ["cyprus-dams-exporter:9877"]
```

Useful queries:

```promql
# Fill level of every reservoir, percent
100 * cyprus_dam_storage_ratio

# Total fill level of all exported reservoirs, percent
100 * sum(cyprus_dam_storage_mcm) / sum(cyprus_dam_capacity_mcm)

# Water now compared with the same day last year, MCM
cyprus_dam_storage_mcm - cyprus_dam_storage_last_year_mcm

# Change in storage over the last week, MCM
delta(cyprus_dam_storage_mcm[7d])
```

Example alerts:

```yaml
groups:
  - name: cyprus-dams
    rules:
      - alert: CyprusDamsApiDown
        expr: cyprus_dams_up == 0
        for: 2h
        annotations:
          summary: fragmata.info API has been failing for 2 hours
      - alert: CyprusDamsReportStale
        expr: time() - cyprus_dams_report_timestamp_seconds > 3 * 86400
        annotations:
          summary: No new reservoir report for more than 3 days
      - alert: CyprusDamLow
        expr: cyprus_dam_storage_ratio < 0.10
        for: 1d
        annotations:
          summary: "{{ $labels.reservoir }} is below 10% of capacity"
```

## Tests

```sh
pip install -r requirements.txt
python -m unittest discover -s tests -v
```

The tests use `tests/sample_reservoirs.json`, a small excerpt of a real API response, and do not
call the network.
