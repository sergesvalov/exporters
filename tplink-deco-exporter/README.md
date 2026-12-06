# TP-Link Deco exporter

Prometheus exporter for a TP-Link Deco Wi-Fi mesh (tested with Deco X10, firmware 1.4.0 and 1.5.0),
read-only. Through the Deco's local web API it reads which client is connected to which Deco and on
which band, how a satellite is linked to the main Deco, the Wi-Fi channels and the load, and exports
them. Works with the Deco in router or access-point mode.

Only the Python standard library is used (AES is implemented in the exporter and checked against
FIPS-197), so the image is plain `python:3.15-alpine`.

## Run

1. Settings: copy `.env.example` to `.env` and set `DECO_HOSTS`, the IP addresses of your Deco
   units in any order. The other settings are optional.
2. Password: copy `deco.env.example` to `deco.env` and put the password there. The Deco local API
   uses the password of the **TP-Link ID** that owns the mesh, the one you sign in to the Deco app
   with.
3. Start:

```sh
docker compose up -d --build
curl -s localhost:9872/metrics | grep ^deco_
```

`.env` and `deco.env` are in `.gitignore`: your addresses and password stay on your machine. The
password reaches the container as a Docker secret (`/run/secrets/deco`), not as an environment
variable. It is read from the file literally, so any characters, `$` included, work, and it is read
again before every poll, so a changed password needs no restart. The container runs as uid 10001; if
you restrict the file to its owner, give it to that uid:
`sudo chown 10001 deco.env && chmod 600 deco.env`.

Without Docker (Python 3.10+):

```sh
DECO_HOSTS=192.168.68.1,192.168.68.2 DECO_PASSWORD=... python tplink_deco_exporter.py
```

## Configuration

All settings are environment variables. They can also come from a JSON file named by
`CONFIG_FILE`, with the same names in lower case (`deco_hosts` as a list, `host_names` as an
object, ...); environment variables win.

| Variable | Default | Meaning |
|----------|---------|---------|
| `DECO_HOSTS` | (required) | IP addresses of the Deco units, comma-separated, any order. |
| `DECO_PASSWORD` | | Password, when `CREDENTIALS_FILE` is not set. |
| `CREDENTIALS_FILE` | | File with a `DECO_PASSWORD=...` line. Docker Compose sets it to the secret. |
| `PORT` | `9872` | Port of `/metrics` and `/health`. |
| `LISTEN_ADDRESS` | `0.0.0.0` | Address to listen on. |
| `POLL_SECONDS` | `120` | How often to read the Deco, seconds (minimum 60: the Deco is slow). |
| `HOST_NAMES` | empty | Names for clients: `ip=name` pairs, comma-separated. Otherwise the name from the Deco app. |

Only the **main** Deco returns the whole mesh and all clients. The exporter logs in to the
addresses in turn and keeps the session of the one that calls itself `master`.

The Deco is slow: 2-6 seconds per request, a whole poll 17-30 seconds, the first one with login up
to a minute. A read that times out or is cut off is retried once; after that the session is dropped
and the next poll logs in again. `/health` returns 200 only after a successful poll.

## Metrics

| Metric | Labels | Meaning |
|--------|--------|---------|
| `deco_up`, `deco_poll_duration_seconds`, `deco_poll_errors_total`, `deco_last_success_timestamp_seconds`, `deco_poll_interval_seconds` | | polling |
| `deco_info` | `deco`, `mac`, `ip`, `model`, `firmware`, `hardware`, `role` | mesh node (`master` / `slave`) |
| `deco_online`, `deco_mesh_connected` | `deco`, `mac` | the node has internet / is in the mesh |
| `deco_backhaul_signal_level` | `deco`, `mac`, `band` | satellite link to the main Deco, app scale 0-3 (3 is good) |
| `deco_backhaul_info` | `deco`, `mac`, `connection` | how a satellite is linked (`2.4GHz,5GHz` or `wired`) |
| `deco_cpu_usage_ratio`, `deco_memory_usage_ratio` | `deco` | load of the main Deco (0-1) |
| `deco_wifi_enabled`, `deco_wifi_channel`, `deco_wifi_bandwidth_mhz` | `band` | mesh radios |
| `deco_client_online` | `mac`, `name`, `ip`, `deco`, `band`, `type` | client in the Deco list (1 = online); `deco`/`band` = where it is connected (`wired` = by cable to a Deco) |
| `deco_client_{down,up}_bits_per_second` | same | current speed to / from the client |
| `deco_clients` | `deco`, `band` | online clients per node and band |

MAC addresses are lower case with `:`, so these metrics can be joined with other exporters by MAC.
The Deco reports speeds in kbit/s; the exporter converts them to bit/s. The API gives no per-client
signal level. The Wi-Fi settings reply also contains the Wi-Fi passwords: the exporter keeps only
the channels from it, and the tests check that no password reaches `/metrics`.

## How it talks to the Deco

The same API as the Deco web page, `https://<deco>/cgi-bin/luci/;stok=<token>/<path>` with a
self-signed certificate. Firmware updates have moved it between schemes: 1.5.0 served it on plain
HTTP only, a later update moved it back to HTTPS with HTTP answering `307`. When one scheme is
refused or redirects to the other, the exporter switches to the other for that Deco and remembers it.

1. `login?form=keys` gives the RSA key for the password, `login?form=auth` the RSA key for request
   signatures and a sequence number.
2. The client picks a random AES key and IV. Every request body is JSON, AES-128-CBC encrypted and
   base64 encoded, signed with RSA (`k=<key>&i=<iv>&h=<md5("admin" + password)>&s=<seq + length>`;
   after login without `k` and `i`). Replies are encrypted the same way.
3. `login?form=login` with the RSA-encrypted password returns `stok`; then
   `device?form=device_list`, `network?form=performance`, `wireless?form=wlan` and
   `client?form=client_list` for each Deco.

## Grafana dashboard

[`grafana/tplink-deco.json`](grafana/tplink-deco.json), "TP-Link Deco (Wi-Fi mesh)": mesh nodes and satellite links, channels, clients per Deco and band, traffic, and for selected devices which Deco and band they were on over time.

Import it in Grafana: **Dashboards → New → Import → Upload dashboard JSON file**, then pick your
Prometheus data source. Or download it directly:

```sh
curl -fsSLO https://raw.githubusercontent.com/sergesvalov/exporters/main/tplink-deco-exporter/grafana/tplink-deco.json
```

The data source is a dashboard variable, so the file also works as is with Grafana file
provisioning. The `Device` variable selects the devices for the per-device panels (All by default).

## Prometheus

```yaml
scrape_configs:
  - job_name: deco
    scrape_interval: 60s
    static_configs:
      - targets: ["tplink-deco-exporter:9872"]
```

## Tests

```sh
python -m unittest discover -s tests -v
```

The tests use `tests/sample_deco.json`, synthetic data in the Deco's format, and a small built-in
RSA key; they do not call the network.
