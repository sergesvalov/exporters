#!/usr/bin/env python3
"""Generates the Grafana dashboard "Cyprus reservoirs" for cyprus-dams-exporter.

    python tools/grafana/cyprus_dams.py     # rewrites cyprus-dams-exporter/grafana/cyprus-dams.json

Metrics: cyprus-dams-exporter/README.md. Shared helpers: dashgen.py.
"""
import os
import sys

from dashgen import *  # noqa: F401,F403  (panels, y, row, stat, ts, table, col, constants)

OUT = os.path.join(ROOT, "cyprus-dams-exporter", "grafana", "cyprus-dams.json")
SEL = 'region=~"$region"'
# Fill level: below 10% restrictions are close, 25%+ tolerable, 50%+ good.
FILL_STEPS = [{"color": "red", "value": None}, {"color": "orange", "value": 0.1},
              {"color": "yellow", "value": 0.25}, {"color": "green", "value": 0.5}]
BY = "reservoir, region"


def bargauge(title, expr, x, w, h, desc=""):
    panels.append({
        "type": "bargauge", "title": title, "id": nid(), "datasource": DS, "description": desc,
        "gridPos": {"h": h, "w": w, "x": x, "y": y[0]},
        "fieldConfig": {"defaults": {"unit": "percentunit", "min": 0, "max": 1, "decimals": 0,
                                     "color": {"mode": "thresholds"},
                                     "thresholds": {"mode": "absolute", "steps": FILL_STEPS}},
                        "overrides": []},
        "options": {"orientation": "horizontal", "displayMode": "gradient", "showUnfilled": True,
                    "valueMode": "color", "namePlacement": "left", "sizing": "auto",
                    "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False}},
        "targets": [tgt(expr, "{{reservoir}}", instant=True)],
        "transformations": [{"id": "sortBy", "options": {"sort": [{"field": "Value", "desc": True}]}}]})


# --- Now -----------------------------------------------------------------------------
row("Now")
stat("API", "cyprus_dams_up", 0, 2, mappings=UP_DOWN, steps=UP_STEPS,
     desc="The last load of the report from fragmata.info succeeded. The exporter calls the API at start and "
          "at REFRESH_TIMES (04:00 and 19:00 Cyprus time by default), after a failure every RETRY_SECONDS")
stat("Report age", "time() - cyprus_dams_report_timestamp_seconds", 2, 3, unit="s",
     steps=[{"color": "green", "value": None}, {"color": "orange", "value": 2 * 86400},
            {"color": "red", "value": 3 * 86400}],
     desc="Time since the date of the published report. It comes out about once a day; more than 3 days "
          "means the source stopped updating")
stat("Total fill", f"sum(cyprus_dam_storage_mcm{{{SEL}}}) / sum(cyprus_dam_capacity_mcm{{{SEL}}})",
     5, 4, unit="percentunit", decimals=1, steps=FILL_STEPS,
     desc="Water in all selected reservoirs as a share of their total capacity")
stat("A year ago", f"sum(cyprus_dam_storage_last_year_mcm{{{SEL}}}) / sum(cyprus_dam_capacity_mcm{{{SEL}}})",
     9, 3, unit="percentunit", decimals=1, steps=FILL_STEPS, desc="The same on this day last year")
stat("Water, MCM", f"sum(cyprus_dam_storage_mcm{{{SEL}}})", 12, 3, decimals=1,
     desc="Now in the selected reservoirs, million cubic metres")
stat("Capacity, MCM", f"sum(cyprus_dam_capacity_mcm{{{SEL}}})", 15, 3, decimals=1)
stat("Inflow 24 h, MCM", f"sum(cyprus_dam_inflow_last_24h_mcm{{{SEL}}})", 18, 3, decimals=3)
stat("Inflow since 1 Oct, MCM", f"sum(cyprus_dam_inflow_since_october_mcm{{{SEL}}})", 21, 3, decimals=2,
     desc="Since the start of the water year (1 October)")
y[0] += 4
bargauge("Fill level", f"max by ({BY}) (cyprus_dam_storage_ratio{{{SEL}}})", 0, 9, 14,
         desc="Share of capacity filled with water, from the latest report")
table("Reservoirs",
      [tgt(f"max by ({BY}) (cyprus_dam_capacity_mcm{{{SEL}}})", "", instant=True, ref="A", fmt="table"),
       tgt(f"max by ({BY}) (cyprus_dam_storage_mcm{{{SEL}}})", "", instant=True, ref="B", fmt="table"),
       tgt(f"max by ({BY}) (cyprus_dam_storage_ratio{{{SEL}}})", "", instant=True, ref="C", fmt="table"),
       tgt(f"max by ({BY}) (cyprus_dam_storage_last_year_ratio{{{SEL}}})", "", instant=True, ref="D", fmt="table"),
       tgt(f"max by ({BY}) (cyprus_dam_inflow_last_24h_mcm{{{SEL}}})", "", instant=True, ref="E", fmt="table"),
       tgt(f"max by ({BY}) (cyprus_dam_inflow_since_october_mcm{{{SEL}}})", "", instant=True, ref="F", fmt="table"),
       tgt(f"max by ({BY}, cycle_phase, restriction_date) (cyprus_dam_forecast_info{{{SEL}}})", "",
           instant=True, ref="G", fmt="table")],
      9, 15, 14,
      {"excludeByName": dict(HIDE, **{"Value #G": True}),
       "indexByName": {"reservoir": 0, "region": 1, "Value #A": 2, "Value #B": 3, "Value #C": 4, "Value #D": 5,
                       "Value #E": 6, "Value #F": 7, "cycle_phase": 8, "restriction_date": 9},
       "renameByName": {"reservoir": "Reservoir", "region": "Region", "Value #A": "Capacity",
                        "Value #B": "Water", "Value #C": "Fill", "Value #D": "A year ago",
                        "Value #E": "Inflow 24 h", "Value #F": "Since 1 Oct", "cycle_phase": "Trend",
                        "restriction_date": "Restrictions"}},
      overrides=[col("Fill", ("unit", "percentunit"), ("decimals", 1),
                     ("thresholds", {"mode": "absolute", "steps": FILL_STEPS}), ("color", {"mode": "thresholds"}),
                     ("custom.cellOptions", {"type": "color-text"})),
                 col("A year ago", ("unit", "percentunit"), ("decimals", 1)),
                 col("Capacity", ("decimals", 1)), col("Water", ("decimals", 1)),
                 col("Inflow 24 h", ("decimals", 3)), col("Since 1 Oct", ("decimals", 2)),
                 col("Trend", ("mappings", [{"type": "value", "options": {
                     "declining": {"text": "declining", "color": "orange"}}}]), ("custom.cellOptions", {"type": "color-text"}))],
      sort=[{"displayName": "Capacity", "desc": True}],
      desc="Volumes in million cubic metres. Trend and Restrictions are the fragmata.info forecast: when, at "
           "the current use, the reservoir reaches the restriction threshold (Not Restricted: it does not)")
y[0] += 14

# --- History ------------------------------------------------------------------------
row("History")
ts("Total fill: now and a year ago",
   [tgt(f"sum(cyprus_dam_storage_mcm{{{SEL}}}) / sum(cyprus_dam_capacity_mcm{{{SEL}}})", "now", ref="A"),
    tgt(f"sum(cyprus_dam_storage_last_year_mcm{{{SEL}}}) / sum(cyprus_dam_capacity_mcm{{{SEL}}})",
        "same day last year", ref="B")],
   0, 12, h=8, unit="percentunit", min_=0, decimals=1,
   desc="The second line is the report's own last-year value for the same date, so the curves compare day by day")
ts("Fill level by reservoir", [tgt(f"max by ({BY}) (cyprus_dam_storage_ratio{{{SEL}}})", "{{reservoir}}")],
   12, 12, h=8, unit="percentunit", min_=0, decimals=1, legend_calcs=["lastNotNull"])
y[0] += 8
ts("Inflow per day", [tgt(f"max by ({BY}) (cyprus_dam_inflow_last_24h_mcm{{{SEL}}}) > 0", "{{reservoir}}")],
   0, 12, h=8, draw="bars", stack=True, decimals=3,
   desc="Million cubic metres per day from the report; spikes after rain")
ts("Water by reservoir, MCM", [tgt(f"max by ({BY}) (cyprus_dam_storage_mcm{{{SEL}}})", "{{reservoir}}")],
   12, 12, h=8, min_=0, decimals=1, legend_calcs=["lastNotNull"])
y[0] += 8

save(sys.argv[1] if len(sys.argv) > 1 else OUT, "Cyprus reservoirs", "cyprus-dams",
     "Cyprus reservoir levels from the daily Water Development Department report (fragmata.info), from "
     "cyprus-dams-exporter (https://github.com/sergesvalov/exporters). Generated by tools/grafana/cyprus_dams.py",
     ["exporters", "cyprus", "water"],
     [query_variable("region", "Region", "label_values(cyprus_dam_capacity_mcm, region)")], time_from="now-30d")
