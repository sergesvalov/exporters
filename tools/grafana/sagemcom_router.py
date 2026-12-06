#!/usr/bin/env python3
"""Generates the Grafana dashboard "Router and Wi-Fi" for sagemcom-router-exporter.

    python tools/grafana/sagemcom_router.py   # rewrites sagemcom-router-exporter/grafana/sagemcom-router.json

Edit the dashboard here, not in the JSON: there are many panels with similar queries.
Metrics: sagemcom-router-exporter/README.md. Shared helpers: dashgen.py.
"""
import os
import sys

from dashgen import *  # noqa: F401,F403  (panels, y, row, stat, ts, timeline, table, col, constants)

OUT = os.path.join(ROOT, "sagemcom-router-exporter", "grafana", "sagemcom-router.json")
CLIENT = 'name=~"$client"'

# --- Internet -----------------------------------------------------------------
row("Internet")
stat("Internet", "router_wan_up", 0, 3, mappings=UP_DOWN, steps=UP_STEPS,
     desc="The router's WAN interface (PPPoE over fibre) is up")
stat("PON", "router_pon_operational", 3, 3, mappings=UP_DOWN, steps=UP_STEPS,
     desc="The optical terminal is registered with the provider's equipment (OLT)")
stat("Fibre signal", "router_optical_rx_power_dbm", 6, 3, unit="dBm", decimals=1, steps=OPTICAL_RX_STEPS,
     desc="Light level from the provider, dBm. Normal for XGS-PON is about -9 to -25; below -27 means a dirty "
          "connector or a bent cable: call the provider")
stat("Fibre transmit", "router_optical_tx_power_dbm", 9, 3, unit="dBm", decimals=1,
     desc="The router's laser power, dBm (usually +4 to +9)")
stat("Optics temperature", "router_optical_temperature_celsius", 12, 3, unit="celsius", decimals=0,
     steps=[{"color": "green", "value": None}, {"color": "orange", "value": 70}, {"color": "red", "value": 80}],
     desc="Temperature of the optical module in the router")
stat("Connected for", "router_wan_status_age_seconds", 15, 3, unit="s",
     desc="How long the internet connection has been up without a reconnect")
stat("Disconnects in range", "resets(router_wan_status_age_seconds[$__range])", 18, 3,
     steps=[{"color": "green", "value": None}, {"color": "orange", "value": 1}],
     desc="How many times the internet connection reconnected in the selected time range")
stat("External IP", "router_wan_info", 21, 3, legend="{{ipv4}}", text_mode="name",
     desc="External address. A change means the PPPoE session reconnected")
y[0] += 4
ts("Internet traffic",
   [tgt("rate(router_wan_received_bytes_total[5m]) * 8", "from internet", ref="A"),
    tgt("rate(router_wan_sent_bytes_total[5m]) * 8", "to internet", ref="B")],
   0, 12, unit="bps", legend_calcs=["mean", "max"], desc="All traffic between the network and the internet")
ts("Fibre signal", [tgt("router_optical_rx_power_dbm", "receive", ref="A")], 12, 6, unit="dBm", decimals=1,
   steps=OPTICAL_RX_STEPS, threshold_style="line+area", min_=-30, max_=-10,
   desc="A falling level means a problem on the provider's line or at the connector")
timeline("Link state",
         [tgt("router_wan_up", "internet", ref="A"), tgt("router_pon_operational", "optics (PON)", ref="B"),
          tgt("router_up", "router API", ref="C")],
         18, 6, 8, ONLINE, desc="Internet down while the optics are fine: the problem is upstream at the provider")
panels[-1]["options"]["legend"]["showLegend"] = False
y[0] += 8

# --- Router -------------------------------------------------------------------------
row("Router")
stat("Router API", "router_up", 0, 3, mappings=[{"type": "value", "options": {
    "0": {"text": "no access", "color": "red"}, "1": {"text": "OK", "color": "green"}}}],
     steps=UP_STEPS, desc="The exporter polled the router successfully within the last 3 poll intervals")
stat("Uptime", "router_uptime_seconds", 3, 3, unit="s", desc="Time since the router's last reboot")
stat("Wi-Fi clients", 'sum by (band) (router_wifi_clients)', 6, 4, legend="{{band}}",
     desc="Active clients per band")
stat("Channel", "router_wifi_radio_channel", 10, 4, legend="{{band}}")
stat("Channel width, MHz", "router_wifi_radio_bandwidth_mhz", 14, 4, legend="{{band}}",
     desc="MHz. 5 GHz: 80 = channels 36-48 without DFS; 160 also takes DFS channels 52-64")
stat("Noise", "router_wifi_radio_noise_dbm", 18, 3, legend="{{band}}", unit="dBm",
     desc="Noise floor, dBm (lower is better)")
stat("Band steering", "router_wifi_band_steering_enabled", 21, 3,
     mappings=[{"type": "value", "options": {"0": {"text": "off"}, "1": {"text": "on"}}}],
     desc="Smart Handover: the router moves clients between bands. Exceptions: router_wifi_steering_excluded")
y[0] += 4
stat("Router memory", "1 - router_memory_free_bytes / router_memory_total_bytes", 0, 4, unit="percentunit",
     decimals=0, steps=[{"color": "green", "value": None}, {"color": "orange", "value": 0.8}, {"color": "red", "value": 0.9}],
     desc="Router memory in use (without caches)")
stat("CPU load", 'router_load_average{period="5m"}', 4, 4, decimals=2,
     desc="Router load average over 5 minutes. Compare with its usual level: a rise together with lag means the "
          "router cannot keep up")
stat("Reboots, total", "router_reboot_count", 8, 4, desc="Router reboot counter, all time")
stat("DFS radar", "sum(router_wifi_radio_radar_detections)", 12, 4,
     steps=[{"color": "green", "value": None}, {"color": "orange", "value": 1}],
     desc="Radar detections on 5 GHz DFS channels: each one forces a channel change and drops clients. "
          "Should be 0 on channels 36-48")
stat("5 GHz channels", 'router_wifi_radio_info{band="5GHz"}', 16, 4, legend="{{channels_in_use}}", text_mode="name",
     desc="Channels the 5 GHz radio occupies at its current width")
stat("LAN ports with link", "sum(router_lan_port_up)", 20, 4, desc="Details: the LAN ports table below")
y[0] += 4

# --- All clients now ---------------------------------------------------------
row("All clients now")
panels.append({
    "type": "bargauge", "title": "Client signal (as the router hears it)", "id": nid(), "datasource": DS,
    "description": "dBm. Green -65 or better, yellow down to -75, orange down to -80, red below -80 (about to drop)",
    "gridPos": {"h": 14, "w": 10, "x": 0, "y": y[0]},
    "fieldConfig": {"defaults": {"unit": "dBm", "min": -95, "max": -30,
                                 "thresholds": {"mode": "absolute", "steps": SIGNAL_STEPS},
                                 "color": {"mode": "thresholds"}}, "overrides": []},
    "options": {"displayMode": "basic", "orientation": "horizontal", "showUnfilled": True, "valueMode": "color",
                "namePlacement": "left", "sizing": "auto",
                "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False}},
    "targets": [tgt('sort(max by (name, band) (router_wifi_client_signal_dbm))', "{{name}} · {{band}}", instant=True)]})
table("Wi-Fi clients",
      [tgt('router_wifi_client_signal_dbm', "", instant=True, ref="A", fmt="table"),
       tgt('router_wifi_client_downlink_rate_mbps', "", instant=True, ref="B", fmt="table"),
       tgt('router_wifi_client_uplink_rate_mbps', "", instant=True, ref="C", fmt="table"),
       tgt('router_wifi_client_associated_since_seconds * 1000', "", instant=True, ref="D", fmt="table")],
      10, 14, 14,
      {"excludeByName": dict(HIDE, ssid=True),
       "indexByName": {"name": 0, "ip": 1, "mac": 2, "band": 3, "Value #A": 4, "Value #B": 5, "Value #C": 6, "Value #D": 7},
       "renameByName": {"name": "Name", "ip": "IP", "mac": "MAC", "band": "Band", "Value #A": "Signal",
                        "Value #B": "Rate to client", "Value #C": "Rate from client", "Value #D": "Connected"}},
      overrides=[col("Signal", ("unit", "dBm"), ("thresholds", {"mode": "absolute", "steps": SIGNAL_STEPS}),
                     ("custom.cellOptions", {"type": "color-text"})),
                 {"matcher": {"id": "byRegexp", "options": "Rate.*"},
                  "properties": [{"id": "unit", "value": "Mbits"}, {"id": "decimals", "value": 0}]},
                 col("Connected", ("unit", "dateTimeFromNow"))],
      sort=[{"displayName": "Signal", "desc": False}])
y[0] += 14

# --- Weak / unstable ---------------------------------------------------------------
row("Weak and unstable devices")
R = "[$__range]"
table("Who had problems in the time range",
      [tgt(f"min by (name) (min_over_time(router_wifi_client_signal_dbm{R}))", "", instant=True, ref="A", fmt="table"),
       tgt(f"avg by (name) (avg_over_time(router_wifi_client_signal_dbm{R}))", "", instant=True, ref="B", fmt="table"),
       tgt(f"sum by (name) (changes(router_wifi_client_associated_since_seconds{R}))", "", instant=True, ref="C", fmt="table"),
       tgt(f"count by (name) (count by (name, band) (count_over_time(router_wifi_client_signal_dbm{R})))", "",
           instant=True, ref="D", fmt="table")],
      0, 24, 8,
      {"excludeByName": HIDE, "indexByName": {"name": 0, "Value #A": 1, "Value #B": 2, "Value #C": 3, "Value #D": 4},
       "renameByName": {"name": "Device", "Value #A": "Worst signal", "Value #B": "Average signal",
                        "Value #C": "Reconnects", "Value #D": "Bands"}},
      overrides=[col("Worst signal", ("unit", "dBm"), ("decimals", 0),
                     ("thresholds", {"mode": "absolute", "steps": SIGNAL_STEPS}), ("custom.cellOptions", {"type": "color-text"})),
                 col("Average signal", ("unit", "dBm"), ("decimals", 0),
                     ("thresholds", {"mode": "absolute", "steps": SIGNAL_STEPS}), ("custom.cellOptions", {"type": "color-text"})),
                 col("Reconnects", ("thresholds", {"mode": "absolute", "steps": [
                     {"color": "green", "value": None}, {"color": "orange", "value": 4}, {"color": "red", "value": 10}]}),
                     ("custom.cellOptions", {"type": "color-text"}))],
      sort=[{"displayName": "Average signal", "desc": False}],
      desc="Devices whose signal fell below -75 dBm or that reconnected more than 5 times in the selected range. "
           "An average below -75: move the device closer, use 2.4 GHz or add an access point. "
           "Bands = 2: the client was moved between 2.4 and 5 GHz",
      extra_transforms=[{"id": "filterByValue", "options": {
          "type": "include", "match": "any",
          "filters": [{"fieldName": "Value #A", "config": {"id": "lower", "options": {"value": -75}}},
                      {"fieldName": "Value #C", "config": {"id": "greater", "options": {"value": 5}}}]}}])
y[0] += 8

# --- Selected clients --------------------------------------------------------
row("Selected devices ($client)")
timeline("Online: seen by the router / Deco, device answers",
         [tgt(f'max by (name) (router_host_active{{{CLIENT}}})', "{{name}} · router", ref="A"),
          # A Deco knows clients by MAC; the name comes from the router's table.
          tgt('max by (rname) (deco_client_online * on (mac) group_left (rname) label_replace('
              f'group by (mac, name) (router_host_active{{{CLIENT}}}), "rname", "$1", "name", "(.*)"))',
              "{{rname}} · Deco", ref="C"),
          tgt('max by (name) (label_replace(up, "ip", "$1", "instance", "([^:]+):.*") * on (ip) group_left (name) '
              f'group by (ip, name) (topk by (ip) (1, router_host_active{{{CLIENT}}})))', "{{name}} · exporter", ref="B")],
         0, 24, 7, ONLINE,
         desc="router: the device is in the router's host table. Deco: the client is in a TP-Link Deco's list "
              "(only with tplink-deco-exporter; behind a Deco mesh the router sees clients unreliably). "
              "exporter: Prometheus scrapes the host itself by its IP (node_exporter, windows_exporter, ...). "
              "All gone at once for long: the device was powered off. Network sees it but the exporter does not: "
              "it hangs or its service stopped. Exact times: the table below")
y[0] += 7
ts("Signal", [tgt(f'max by (name, band) (router_wifi_client_signal_dbm{{{CLIENT}}})', "{{name}} · {{band}}")],
   0, 12, unit="dBm", steps=SIGNAL_STEPS, threshold_style="line+area", min_=-95, max_=-40,
   desc="How the router hears the client. Background: quality zones; below -80 dBm the link drops",
   legend_calcs=["min", "mean", "lastNotNull"])
timeline("Band",
         [tgt(f'(max by (name) (0 * router_wifi_client_signal_dbm{{{CLIENT},band="5GHz"}} + 5)) '
              f'or (max by (name) (0 * router_wifi_client_signal_dbm{{{CLIENT},band="2.4GHz"}} + 2.4))', "{{name}}")],
         12, 12, 8, [{"type": "value", "options": {
             "2.4": {"text": "2.4 GHz", "color": "#8F3BB8", "index": 0},
             "5": {"text": "5 GHz", "color": "#1F60C4", "index": 1}}}],
         desc="Which band the client was on. Frequent changes: band steering or a poor signal")
y[0] += 8
ts("Reconnects per hour",
   [tgt(f'sum by (name) (changes((max by (name) (router_wifi_client_associated_since_seconds{{{CLIENT}}}))[1h:1m]))', "{{name}}")],
   0, 8, unit="none", desc="How many times the client associated again (band changes included) in the last hour",
   legend_calcs=["max", "lastNotNull"])
ts("PHY rate",
   [tgt(f'max by (name) (router_wifi_client_downlink_rate_mbps{{{CLIENT}}})', "{{name}} to client", ref="A"),
    tgt(f'max by (name) (router_wifi_client_uplink_rate_mbps{{{CLIENT}}})', "{{name}} from client", ref="B")],
   8, 8, unit="Mbits", desc="Last radio-level rate. 1-6 Mbit/s: the client was idle or the link is poor")
ts("Retransmissions",
   [tgt(f'sum by (name) (rate(router_wifi_client_retransmissions_total{{{CLIENT}}}[5m]))', "{{name}}")],
   16, 8, unit="pps", desc="Packets per second the router had to send to the client again")
y[0] += 8

# --- Devices in the network ----------------------------------------------------------
row("Devices in the network")
stat("New in 7 days", "count((time() - router_host_first_seen_timestamp_seconds) < 7 * 86400) or vector(0)", 0, 4, h=8,
     steps=[{"color": "green", "value": None}, {"color": "orange", "value": 1}],
     desc="Devices that were never in the router's table before. The list is on the right")
table("New devices",
      [tgt("router_host_first_seen_timestamp_seconds * 1000", "", instant=True, ref="A", fmt="table"),
       tgt("router_host_active", "", instant=True, ref="B", fmt="table")],
      4, 10, 8,
      {"excludeByName": HIDE, "indexByName": {"Value #A": 0, "name": 1, "ip": 2, "mac": 3, "interface": 4, "Value #B": 5},
       "renameByName": {"Value #A": "First seen", "name": "Name", "ip": "IP", "mac": "MAC", "interface": "Connection",
                        "Value #B": "Now"}},
      overrides=[col("First seen", ("unit", "dateTimeAsIso")),
                 col("Now", ("mappings", ONLINE), ("custom.cellOptions", {"type": "color-text"}))],
      sort=[{"displayName": "First seen", "desc": True}],
      desc="When a device first appeared in the network. Devices present at the exporter's first run are the "
           "baseline and are not listed. An unknown one: check its MAC and IP",
      extra_transforms=[{"id": "filterByValue", "options": {
          "type": "include", "match": "any",
          "filters": [{"fieldName": "Value #A", "config": {"id": "isNotNull", "options": {}}}]}}])
table("When devices came and went ($client)",
      [tgt(f"router_host_active_change_timestamp_seconds{{{CLIENT}}} * 1000", "", instant=True, ref="A", fmt="table"),
       tgt(f"router_host_active{{{CLIENT}}}", "", instant=True, ref="B", fmt="table")],
      14, 10, 8,
      {"excludeByName": dict(HIDE, mac=True, interface=True),
       "indexByName": {"name": 0, "ip": 1, "link": 2, "Value #B": 3, "Value #A": 4},
       "renameByName": {"name": "Name", "ip": "IP", "link": "Port / band", "Value #B": "Now",
                        "Value #A": "Since"}},
      overrides=[col("Since", ("unit", "dateTimeAsIso")),
                 col("Now", ("mappings", ONLINE), ("custom.cellOptions", {"type": "color-text"}))],
      sort=[{"displayName": "Since", "desc": True}],
      desc="Exact time (router clock) when the device last appeared in the network or left it")
y[0] += 8
table("Router LAN ports",
      [tgt("router_lan_port_up", "", instant=True, ref="A", fmt="table"),
       tgt("router_lan_port_speed_mbps", "", instant=True, ref="B", fmt="table"),
       tgt("router_lan_port_hosts", "", instant=True, ref="C", fmt="table"),
       tgt("rate(router_lan_port_received_bytes_total[10m]) * 8", "", instant=True, ref="D", fmt="table"),
       tgt("rate(router_lan_port_sent_bytes_total[10m]) * 8", "", instant=True, ref="E", fmt="table"),
       tgt("sum by (port) (increase(router_lan_port_errors_total[$__range]))", "", instant=True, ref="F", fmt="table")],
      0, 12, 7,
      {"excludeByName": HIDE,
       "indexByName": {"port": 0, "Value #A": 1, "Value #B": 2, "Value #C": 3, "Value #D": 4, "Value #E": 5, "Value #F": 6},
       "renameByName": {"port": "Port", "Value #A": "Link", "Value #B": "Speed", "Value #C": "Devices",
                        "Value #D": "Receive (from devices)", "Value #E": "Transmit (to devices)",
                        "Value #F": "Errors in range"}},
      overrides=[col("Link", ("mappings", ONLINE), ("custom.cellOptions", {"type": "color-text"})),
                 col("Speed", ("unit", "Mbits")),
                 col("Receive (from devices)", ("unit", "bps")), col("Transmit (to devices)", ("unit", "bps")),
                 col("Errors in range", ("decimals", 0), ("thresholds", {"mode": "absolute", "steps": [
                     {"color": "green", "value": None}, {"color": "red", "value": 1}]}),
                     ("custom.cellOptions", {"type": "color-text"}))],
      sort=[{"displayName": "Port", "desc": False}],
      desc="The router's LAN ports. 100 instead of 1000 Mbit/s, or errors: a bad cable or connector. "
           "Which devices are behind a port: Port / band in the table above")
ts("LAN port traffic",
   [tgt("rate(router_lan_port_received_bytes_total[5m]) * 8 > 0", "{{port}} from devices", ref="A"),
    tgt("rate(router_lan_port_sent_bytes_total[5m]) * 8 > 0", "{{port}} to devices", ref="B")],
   12, 12, h=7, unit="bps")
y[0] += 7

# --- Radios ---------------------------------------------------------------------
row("Radios")
ts("Traffic per band",
   [tgt('rate(router_wifi_radio_sent_bytes_total[5m]) * 8', "{{band}} to clients", ref="A"),
    tgt('rate(router_wifi_radio_received_bytes_total[5m]) * 8', "{{band}} from clients", ref="B")],
   0, 12, unit="bps", legend_calcs=["mean", "max"])
ts("Noise floor", [tgt("router_wifi_radio_noise_dbm", "{{band}}")], 12, 6, unit="dBm",
   desc="Rising noise: neighboring networks or interference on the channel")
ts("Clients per band", [tgt("sum by (band) (router_wifi_clients)", "{{band}}")], 18, 6, unit="none")
y[0] += 8

# --- Neighbors ------------------------------------------------------------------
row("Neighboring networks")
stat("Neighbors on our channels", "router_wifi_neighbors_overlapping", 0, 4, legend="{{band}}",
     steps=[{"color": "green", "value": None}, {"color": "orange", "value": 1}],
     desc="Neighbor access points whose channel falls into our radio's channels: they share the air with us. "
          "Many with a strong signal: change the channel")
stat("Last scan", "router_wifi_neighbor_scan_timestamp_seconds * 1000", 0, 4, unit="dateTimeFromNow",
     desc="The exporter scans once a day at NEIGHBOR_SCAN_AT, or on demand: "
          "docker exec sagemcom-router-exporter python sagemcom_router_exporter.py scan")
panels[-1]["gridPos"]["y"] = y[0] + 4
panels.append({
    "type": "bargauge", "title": "Access points per channel", "id": nid(), "datasource": DS,
    "description": "How many neighbor access points are on each channel (last scan)",
    "gridPos": {"h": 8, "w": 6, "x": 4, "y": y[0]},
    "fieldConfig": {"defaults": {"unit": "none", "min": 0, "decimals": 0, "color": {"mode": "fixed", "fixedColor": "#5794F2"},
                                 "thresholds": {"mode": "absolute", "steps": [{"color": "green", "value": None}]}},
                    "overrides": []},
    "options": {"displayMode": "basic", "orientation": "horizontal", "showUnfilled": True, "valueMode": "color",
                "namePlacement": "left", "sizing": "auto",
                "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False}},
    "targets": [tgt('sort_desc(router_wifi_neighbors)', "{{band}} · channel {{channel}}", instant=True)]})
table("Neighbor access points (last scan)",
      [tgt("router_wifi_neighbor_signal_dbm", "", instant=True, ref="A", fmt="table")],
      10, 14, 8,
      {"excludeByName": HIDE,
       "indexByName": {"ssid": 0, "band": 1, "channel": 2, "width": 3, "overlaps": 4, "Value": 5, "bssid": 6},
       "renameByName": {"ssid": "Network", "band": "Band", "channel": "Channel", "width": "Width",
                        "overlaps": "On our channels", "Value": "Signal", "bssid": "BSSID"}},
      overrides=[col("Signal", ("unit", "dBm"), ("thresholds", {"mode": "absolute", "steps": [
                     {"color": "green", "value": None}, {"color": "yellow", "value": -80}, {"color": "orange", "value": -70}]}),
                     ("custom.cellOptions", {"type": "color-text"})),
                 col("Network", ("mappings", [{"type": "special", "options": {"match": "empty", "result": {"text": "(hidden)"}}}])),
                 col("On our channels", ("mappings", [{"type": "value", "options": {
                     "yes": {"text": "yes", "color": "orange"}, "no": {"text": "no", "color": "text"}}}]),
                     ("custom.cellOptions", {"type": "color-text"}))],
      sort=[{"displayName": "Signal", "desc": True}],
      desc="A neighbor's signal as our router hears it. A neighbor on our channels stronger than -70 dBm takes a "
           "noticeable share of the air")
y[0] += 8

save(sys.argv[1] if len(sys.argv) > 1 else OUT, "Router and Wi-Fi (Sagemcom)", "sagemcom-router",
     "Sagemcom router metrics from sagemcom-router-exporter (https://github.com/sergesvalov/exporters). "
     "Generated by tools/grafana/sagemcom_router.py",
     ["exporters", "network", "wifi"],
     [query_variable("client", "Device", "label_values(router_host_active, name)")])
