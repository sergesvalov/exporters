# Sagemcom router exporter

Prometheus exporter for Sagemcom home routers with the GUI 2.0 JSON API (the web interface that
talks to `/cgi/json-req`; many ISP-branded fibre boxes use it). It reads the router's own API, the
same one its settings page uses, and exports:

* Wi-Fi: signal, band and reconnects of every client, radio state, neighboring networks;
* internet: PPPoE, external IP, disconnects, traffic, optical (PON) signal level;
* the router itself: uptime, memory, load, LAN ports;
* devices on the network: when each one appeared and disappeared, new devices.

Only the Python standard library is used, so the image is plain `python:3.13-alpine`.

## Run

1. Settings: copy `.env.example` to `.env` and set `ROUTER_URL`, the address of your router's web
   interface. The other settings are optional.
2. Login: copy `router.env.example` to `router.env` and put the login and password of the router's
   web interface there.
3. Start:

```sh
docker compose up -d --build
curl -s localhost:9871/metrics | grep ^router_
```

`.env` and `router.env` are in `.gitignore`: your address, login and password stay on your machine.
The password reaches the container as a Docker secret (`/run/secrets/router`), not as an
environment variable, and is read from the file literally, so any characters, `$` included, work.
The container runs as uid 10001; if you restrict the file to its owner, give it to that uid:
`sudo chown 10001 router.env && chmod 600 router.env`.

Without Docker (Python 3.10+):

```sh
ROUTER_URL=http://192.168.1.1 ROUTER_USER=... ROUTER_PASSWORD=... DATA_DIR=./data \
    python sagemcom_router_exporter.py
```

## Configuration

All settings are environment variables. They can also come from a JSON file named by
`CONFIG_FILE`, with the same names in lower case (`router_url`, `poll_seconds`, `host_names` as an
object, `collect` as a list, ...); environment variables win.

| Variable | Default | Meaning |
|----------|---------|---------|
| `ROUTER_URL` | (required) | Router web interface, for example `http://192.168.1.1`. |
| `ROUTER_USER`, `ROUTER_PASSWORD` | | Router login, when `CREDENTIALS_FILE` is not set. |
| `CREDENTIALS_FILE` | | File with `ROUTER_USER=...` and `ROUTER_PASSWORD=...` lines. Docker Compose sets it to the secret. |
| `PORT` | `9871` | Port of `/metrics` and `/health`. |
| `LISTEN_ADDRESS` | `0.0.0.0` | Address to listen on. |
| `POLL_SECONDS` | `120` | How often to read the router, seconds (minimum 30). |
| `COLLECT` | all | Data blocks to read, comma-separated: `wifi_clients`, `radios`, `hosts`, `device_info`, `steering`, `wan`, `optical`, `lan_ports`, `neighbors`. |
| `WAN_INTERFACE` | `IP_DATA` | Alias of the router's IP interface that carries the internet connection. |
| `NEIGHBOR_SCAN_AT` | empty | Time (`HH:MM`, local) of a nightly neighbor Wi-Fi scan; empty means only on demand. |
| `HOST_NAMES` | empty | Names for hosts: `ip=name` pairs, comma-separated, for example `192.168.1.10=nas,192.168.1.20=laptop`. Otherwise the router's name, else the IP. |
| `DATA_DIR` | `/data` | State directory (see below). |

Every poll is one HTTP request with all enabled blocks; the login session is kept between polls
and renewed once on error. Prometheus scrapes get the last snapshot and never reach the router. A
disabled block is not requested and has no metrics. `wifi_clients` reads the radios and SSIDs too,
since a client's band comes from them; without `hosts`, clients are named by MAC.

`/health` returns 200 only after a successful poll, so the container's health check fails when the
login is wrong or the router's API has changed.

## Neighbor Wi-Fi scan

The scan makes the router listen on every channel for about 2 seconds: Wi-Fi clients see a latency
spike of 100-200 ms but no loss. It therefore runs only at `NEIGHBOR_SCAN_AT` (once a day, within
an hour after that time) and on demand:

```sh
docker exec sagemcom-router-exporter python sagemcom_router_exporter.py scan
```

The manual scan prints the neighbors (`OURS` marks those on our radio's channels). The result stays
on the router and is read by every poll. "On our channels" means: on 5 GHz the neighbor's primary
channel is one of our radio's `ChannelsInUse`; on 2.4 GHz it is less than 5 channels away.

## State (`DATA_DIR`)

* `hosts_first_seen.json`: when each MAC first appeared in the router's host table. Everything
  present at the first run is the baseline and gets no timestamp, so
  `router_host_first_seen_timestamp_seconds` exists only for devices that joined later. Delete the
  file to start a new baseline.
* `neighbor_scan.json`: time and result of the last scan made by the exporter.

Docker Compose keeps this directory in the `router-data` volume.

## Metrics

| Metric | Labels | Meaning |
|--------|--------|---------|
| `router_up` | | 1 if the router was polled successfully within the last 3 poll intervals |
| `router_poll_interval_seconds`, `router_poll_duration_seconds`, `router_poll_errors_total`, `router_last_success_timestamp_seconds` | | polling |
| `router_poll_section_enabled` | `section` | blocks requested (`COLLECT`) |
| `router_info` | `model`, `firmware`, `hardware` | model and firmware |
| `router_uptime_seconds`, `router_reboot_count` | | uptime and reboot counter |
| `router_memory_total_bytes`, `router_memory_free_bytes` | | router memory |
| `router_load_average` | `period` | load average (`1m`, `5m`, `15m`) |
| `router_wan_up`, `router_wan_ppp_connected` | | internet interface up, PPP connected |
| `router_wan_status_age_seconds` | | seconds since the WAN last changed state; drops to 0 on reconnect, so `resets()` counts disconnects |
| `router_wan_info` | `ipv4`, `type`, `status`, `last_error` | external IP, PPP status and last PPP error |
| `router_wan_{sent,received}_{bytes,packets}_total`, `router_wan_{errors,discards}_total` | (`direction`) | internet traffic |
| `router_pon_operational`, `router_pon_state_info` | (`state`) | the optical terminal is registered with the provider |
| `router_optical_rx_power_dbm`, `router_optical_tx_power_dbm` | `interface` | received light level and laser power |
| `router_optical_up`, `router_optical_temperature_celsius`, `router_optical_voltage_volts`, `router_optical_bias_current_milliamps`, `router_optical_alarm` | `interface` (`alarm`) | optical module state |
| `router_optical_*_total` | `interface` | optical interface traffic and errors |
| `router_lan_port_up`, `router_lan_port_speed_mbps`, `router_lan_port_hosts` | `port` | LAN port link, speed, active hosts behind it |
| `router_lan_port_*_total` | `port` (`direction`) | LAN port traffic, errors, discards |
| `router_wifi_radio_up`, `_channel`, `_bandwidth_mhz`, `_auto_channel`, `_noise_dbm` | `band` | 2.4 / 5 GHz radio |
| `router_wifi_radio_info` | `band`, `channels_in_use`, `standards` | channels the radio occupies, standards |
| `router_wifi_radio_radar_detections` | `band` | DFS radar detections |
| `router_wifi_radio_{sent,received}_{bytes,packets}_total`, `router_wifi_radio_errors_total` | `band` (`direction`) | radio traffic and errors |
| `router_wifi_clients` | `band`, `ssid` | active clients |
| `router_wifi_client_signal_dbm` | `mac`, `name`, `ip`, `band`, `ssid` | client signal as the router hears it |
| `router_wifi_client_{downlink,uplink}_rate_mbps` | same | last PHY rate |
| `router_wifi_client_associated_since_seconds` | same | start of the current association; a change means a reconnect or band switch |
| `router_wifi_client_{retransmissions,failed_retransmissions,sent_packets,received_packets}_total` | same | counters (not kept for every client) |
| `router_host_active` | `mac`, `ip`, `name`, `interface` | host in the router's table, 1 = active |
| `router_host_active_change_timestamp_seconds` | same + `link` | when the router last saw the host come or go |
| `router_host_first_seen_timestamp_seconds` | `mac`, `ip`, `name`, `interface` | when the host first appeared (only hosts new since the baseline) |
| `router_wifi_band_steering_enabled`, `router_wifi_roaming_enabled` | | Smart Handover settings |
| `router_wifi_steering_excluded` | `mac`, `name` | devices excluded from band steering |
| `router_wifi_neighbor_signal_dbm` | `bssid`, `ssid`, `band`, `channel`, `width`, `overlaps` | neighbor access point from the last scan |
| `router_wifi_neighbors` | `band`, `channel` | neighbor access points per channel |
| `router_wifi_neighbors_overlapping` | `band` | neighbor access points on our radio's channels |
| `router_wifi_neighbor_scan_timestamp_seconds`, `router_wifi_neighbor_scan_state` | (`state`) | last scan by the exporter, scan state on the router |

Signal scale: -65 dBm or better is good, down to -75 is fine, down to -80 is weak, below -80 the
link drops. Optical (XGS-PON) receive level is normally about -9 to -25 dBm; below -27 dBm look for
a dirty connector or a bent fibre.

## How it talks to the router

`POST /cgi/json-req` with a form field `req=<json>`. Login is the `logIn` method with a sha512
digest; the password itself is never sent:

```
cred = sha512(user + ":" + nonce + ":" + sha512(password))      # nonce is empty before login
auth = sha512(cred + ":" + request_id + ":" + cnonce + ":JSON:/cgi/json-req")
```

Data is one `getValue` request for the xpaths of all enabled blocks. API quirks handled by the
exporter: the JSON sometimes has trailing commas (`,}`); the client list keeps stale entries for
both bands (only `Active` ones are exported); many devices have no name in the host table.

## Grafana dashboard

[`grafana/sagemcom-router.json`](grafana/sagemcom-router.json), "Router and Wi-Fi (Sagemcom)": internet and fibre line, router health, Wi-Fi clients and their signal, weak and unstable devices, new devices, LAN ports, radios and neighboring networks.

Import it in Grafana: **Dashboards → New → Import → Upload dashboard JSON file**, then pick your
Prometheus data source. Or download it directly:

```sh
curl -fsSLO https://raw.githubusercontent.com/sergesvalov/exporters/main/sagemcom-router-exporter/grafana/sagemcom-router.json
```

The data source is a dashboard variable, so the file also works as is with Grafana file
provisioning. The `Device` variable selects the devices for the per-device panels (All by default).

## Prometheus

```yaml
scrape_configs:
  - job_name: router
    scrape_interval: 60s
    static_configs:
      - targets: ["sagemcom-router-exporter:9871"]
```

## Tests

```sh
python -m unittest discover -s tests -v
```

The tests use `tests/sample_router.json`, synthetic data in the router's format, and do not call
the network.
