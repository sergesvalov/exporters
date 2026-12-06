#!/usr/bin/env python3
"""Generates the Grafana dashboard "TP-Link Deco (Wi-Fi mesh)" for tplink-deco-exporter.

    python tools/grafana/tplink_deco.py     # rewrites tplink-deco-exporter/grafana/tplink-deco.json

Metrics: tplink-deco-exporter/README.md. Shared helpers: dashgen.py.
"""
import os
import sys

from dashgen import *  # noqa: F401,F403  (panels, y, row, stat, ts, timeline, table, col, constants)

OUT = os.path.join(ROOT, "tplink-deco-exporter", "grafana", "tplink-deco.json")
CLIENT = 'name=~"$client"'
# Satellite link to the main Deco, as in the Deco app: 0-3, higher is better.
BACKHAUL = [{"type": "value", "options": {"0": {"text": "none", "color": "red"}, "1": {"text": "poor", "color": "red"},
                                          "2": {"text": "fair", "color": "orange"}, "3": {"text": "good", "color": "green"}}}]
BACKHAUL_STEPS = [{"color": "red", "value": None}, {"color": "orange", "value": 2}, {"color": "green", "value": 3}]

# --- Mesh -------------------------------------------------------------------------
row("Deco")
stat("Deco API", "deco_up", 0, 3, mappings=UP_DOWN, steps=UP_STEPS,
     desc="The exporter polled the main Deco successfully within the last 3 poll intervals")
stat("Nodes in mesh", "sum(deco_mesh_connected)", 3, 3, desc="How many Deco units are connected to the mesh")
stat("Satellite link", "deco_backhaul_signal_level", 6, 6, legend="{{deco}} · {{band}}", mappings=BACKHAUL,
     steps=BACKHAUL_STEPS,
     desc="How a satellite hears the main Deco (Deco app scale: 3 good, 2 fair, 1 poor). All traffic of the "
          "satellite's clients goes over this link; if it is poor, move the satellite closer")
stat("Channel", "deco_wifi_channel", 12, 4, legend="{{band}}",
     desc="Deco channels. Another access point (for example the ISP router's own Wi-Fi) on the same channels "
          "interferes: turn it off or move it to other channels")
stat("Width, MHz", "deco_wifi_bandwidth_mhz", 16, 4, legend="{{band}}",
     desc="40 MHz on 2.4 GHz takes most of the band and collides with neighbors; 20 MHz is more robust")
stat("CPU", "deco_cpu_usage_ratio", 20, 2, unit="percentunit", decimals=0, desc="CPU usage of the main Deco")
stat("Memory", "deco_memory_usage_ratio", 22, 2, unit="percentunit", decimals=0, desc="Memory usage of the main Deco")
y[0] += 4
table("Nodes",
      [tgt("deco_info", "", instant=True, ref="A", fmt="table"),
       tgt("deco_mesh_connected", "", instant=True, ref="B", fmt="table"),
       tgt("sum by (deco) (deco_clients)", "", instant=True, ref="C", fmt="table")],
      0, 12, 6,
      {"excludeByName": dict(HIDE, **{"Value #A": True, "hardware": True}),
       "indexByName": {"deco": 0, "role": 1, "ip": 2, "mac": 3, "model": 4, "firmware": 5, "Value #B": 6, "Value #C": 7},
       "renameByName": {"deco": "Deco", "role": "Role", "ip": "IP", "mac": "MAC", "model": "Model", "firmware": "Firmware",
                        "Value #B": "In mesh", "Value #C": "Clients"}},
      overrides=[col("In mesh", ("mappings", ONLINE), ("custom.cellOptions", {"type": "color-text"})),
                 col("Role", ("mappings", [{"type": "value", "options": {"master": {"text": "main"},
                                                                          "slave": {"text": "satellite"}}}]))],
      sort=[{"displayName": "Role", "desc": False}])
ts("Satellite link to the main Deco", [tgt("deco_backhaul_signal_level", "{{deco}} · {{band}}")], 12, 6, h=6,
   steps=BACKHAUL_STEPS, threshold_style="line+area", min_=0, max_=3, decimals=0,
   desc="Dips: the satellite was losing the main Deco, so all its clients lagged at that time")
ts("Clients per Deco", [tgt("sum by (deco, band) (deco_clients)", "{{deco}} · {{band}}")], 18, 6, h=6)
y[0] += 6

# --- Clients now ------------------------------------------------------------------
row("Clients now")
table("Deco clients",
      [tgt("deco_client_online == 1", "", instant=True, ref="A", fmt="table"),
       tgt("deco_client_down_bits_per_second", "", instant=True, ref="B", fmt="table"),
       tgt("deco_client_up_bits_per_second", "", instant=True, ref="C", fmt="table")],
      0, 14, 12,
      {"excludeByName": dict(HIDE, **{"Value #A": True}),
       "indexByName": {"name": 0, "ip": 1, "mac": 2, "deco": 3, "band": 4, "type": 5, "Value #B": 6, "Value #C": 7},
       "renameByName": {"name": "Name", "ip": "IP", "mac": "MAC", "deco": "Deco", "band": "Band", "type": "Type",
                        "Value #B": "To client", "Value #C": "From client"}},
      overrides=[col("To client", ("unit", "bps")), col("From client", ("unit", "bps"))],
      sort=[{"displayName": "Deco", "desc": False}],
      desc="Online clients: which Deco and band they are connected to, current speed. The Deco does not know the "
           "IP of every client; look such a client up by MAC (for example on the router's dashboard)",
      extra_transforms=[{"id": "filterByValue", "options": {
          "type": "include", "match": "any",
          "filters": [{"fieldName": "Value #A", "config": {"id": "isNotNull", "options": {}}}]}}])
ts("Traffic to clients (top 8)", [tgt("topk(8, deco_client_down_bits_per_second > 0)", "{{name}}")], 14, 10, h=6,
   unit="bps", desc="Current speed as reported by the Deco (updated once per poll)")
y[0] += 6
ts("Traffic from clients (top 8)", [tgt("topk(8, deco_client_up_bits_per_second > 0)", "{{name}}")], 14, 10, h=6,
   unit="bps")
y[0] += 6

# --- Selected clients ---------------------------------------------------------------
row("Selected devices ($client)")
timeline("Connected to which Deco and band",
         [tgt(f"max by (name, deco, band) (deco_client_online{{{CLIENT}}} == 1)", "{{name}} · {{deco}} · {{band}}")],
         0, 24, 7, [{"type": "value", "options": {"1": {"text": "connected", "color": "#1F60C4"}}}],
         desc="One line per Deco and band. Frequent jumps between lines: the client roams between Deco units or "
              "bands; gaps in every line: the client was offline")
y[0] += 7
stat("Deco / band combinations in range",
     f"count by (name) (count by (name, deco, band) (count_over_time(deco_client_online{{{CLIENT}}}[$__range])))",
     0, 6, h=7, legend="{{name}}",
     steps=[{"color": "green", "value": None}, {"color": "orange", "value": 3}],
     desc="How many different Deco and band combinations the client used in the time range. 1: it stayed put; "
          "3-4: it moved between Deco units and bands; how often, see the timeline above")
ts("Speed", [tgt(f"max by (name) (deco_client_down_bits_per_second{{{CLIENT}}})", "{{name}} to client", ref="A"),
             tgt(f"max by (name) (deco_client_up_bits_per_second{{{CLIENT}}})", "{{name}} from client", ref="B")],
   6, 18, h=7, unit="bps")
y[0] += 7

save(sys.argv[1] if len(sys.argv) > 1 else OUT, "TP-Link Deco (Wi-Fi mesh)", "tplink-deco",
     "TP-Link Deco Wi-Fi mesh metrics from tplink-deco-exporter (https://github.com/sergesvalov/exporters). "
     "Generated by tools/grafana/tplink_deco.py",
     ["exporters", "network", "wifi"],
     [query_variable("client", "Device", "label_values(deco_client_online, name)")])
