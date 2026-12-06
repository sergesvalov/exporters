"""Shared helpers of the Grafana dashboard generators in this folder.

Panels accumulate in `panels`; the current grid row is `y[0]`; `save()` writes the dashboard JSON.
Every query uses the `datasource` dashboard variable, so the dashboard works with any Prometheus
data source, whether it is imported in the Grafana UI or provisioned from a file.
"""
import json
import os

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
panels = []
pid = [0]
y = [0]


def nid():
    pid[0] += 1
    return pid[0]


DS = {"type": "prometheus", "uid": "${datasource}"}


def tgt(expr, legend="", instant=False, ref="A", fmt=None):
    t = {"datasource": DS, "expr": expr, "legendFormat": legend, "refId": ref}
    if instant:
        t["instant"] = True
        t["range"] = False
    if fmt:
        t["format"] = fmt
    return t


def row(title):
    panels.append({"type": "row", "title": title, "collapsed": False, "id": nid(),
                   "gridPos": {"h": 1, "w": 24, "x": 0, "y": y[0]}, "panels": []})
    y[0] += 1


SIGNAL_STEPS = [{"color": "red", "value": None}, {"color": "orange", "value": -80},
                {"color": "yellow", "value": -75}, {"color": "green", "value": -65}]
UP_DOWN = [{"type": "value", "options": {"0": {"text": "down", "color": "red"}, "1": {"text": "OK", "color": "green"}}}]
UP_STEPS = [{"color": "red", "value": None}, {"color": "green", "value": 1}]
# XGS-PON, class N1: the receiver works from about -28 to -9 dBm.
OPTICAL_RX_STEPS = [{"color": "red", "value": None}, {"color": "orange", "value": -27}, {"color": "green", "value": -25},
                    {"color": "orange", "value": -9}, {"color": "red", "value": -7}]


def stat(title, expr, x, w, h=4, unit="none", mappings=None, steps=None, legend="", desc="", decimals=None,
         text_mode=None):
    p = {"type": "stat", "title": title, "id": nid(), "datasource": DS, "description": desc,
         "gridPos": {"h": h, "w": w, "x": x, "y": y[0]},
         "fieldConfig": {"defaults": {"unit": unit, "mappings": mappings or [],
                                      "thresholds": {"mode": "absolute", "steps": steps or [{"color": "text", "value": None}]}},
                         "overrides": []},
         "options": {"colorMode": "value" if steps else "none", "graphMode": "none", "justifyMode": "auto",
                     "orientation": "auto", "textMode": text_mode or ("value_and_name" if legend else "value"),
                     "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False}},
         "targets": [tgt(expr, legend, instant=True)]}
    if decimals is not None:
        p["fieldConfig"]["defaults"]["decimals"] = decimals
    panels.append(p)


def ts(title, targets, x, w, h=8, unit="none", steps=None, desc="", threshold_style="off", min_=None, max_=None,
       draw="line", stack=False, legend_calcs=None, decimals=None):
    d = {"unit": unit, "custom": {"drawStyle": draw, "lineWidth": 2, "fillOpacity": 0 if draw == "line" else 80,
                                  "showPoints": "never", "spanNulls": False, "lineInterpolation": "linear",
                                  "thresholdsStyle": {"mode": threshold_style},
                                  "stacking": {"mode": "normal" if stack else "none", "group": "A"},
                                  "axisSoftMin": min_, "axisSoftMax": max_},
         "color": {"mode": "palette-classic"},
         "thresholds": {"mode": "absolute", "steps": steps or [{"color": "green", "value": None}]}}
    d["custom"] = {k: v for k, v in d["custom"].items() if v is not None}
    if decimals is not None:
        d["decimals"] = decimals
    panels.append({"type": "timeseries", "title": title, "id": nid(), "datasource": DS, "description": desc,
                   "gridPos": {"h": h, "w": w, "x": x, "y": y[0]},
                   "fieldConfig": {"defaults": d, "overrides": []},
                   "options": {"legend": {"displayMode": "table" if legend_calcs else "list", "placement": "bottom",
                                          "showLegend": True, "calcs": legend_calcs or []},
                               "tooltip": {"mode": "multi", "sort": "desc"}},
                   "targets": targets})


def timeline(title, targets, x, w, h, mappings, desc=""):
    panels.append({
        "type": "state-timeline", "title": title, "id": nid(), "datasource": DS, "description": desc,
        "gridPos": {"h": h, "w": w, "x": x, "y": y[0]},
        "fieldConfig": {"defaults": {"color": {"mode": "thresholds"},
                                     "thresholds": {"mode": "absolute", "steps": [{"color": "transparent", "value": None}]},
                                     "mappings": mappings, "custom": {"fillOpacity": 85, "lineWidth": 0}}, "overrides": []},
        "options": {"showValue": "never", "mergeValues": True, "alignValue": "left", "rowHeight": 0.8,
                    "legend": {"showLegend": False, "displayMode": "list", "placement": "bottom"},
                    "tooltip": {"mode": "single"}},
        "targets": targets})


def table(title, targets, x, w, h, organize, overrides=None, sort=None, desc="", extra_transforms=None):
    panels.append({
        "type": "table", "title": title, "id": nid(), "datasource": DS, "description": desc,
        "gridPos": {"h": h, "w": w, "x": x, "y": y[0]},
        "fieldConfig": {"defaults": {"custom": {"align": "auto", "cellOptions": {"type": "auto"}}},
                        "overrides": overrides or []},
        "options": {"showHeader": True, "sortBy": sort or [], "cellHeight": "sm"},
        "targets": targets,
        "transformations": [{"id": "merge", "options": {}}] + (extra_transforms or []) +
                           [{"id": "organize", "options": organize}]})


def col(name, *props):
    return {"matcher": {"id": "byName", "options": name}, "properties": [{"id": k, "value": v} for k, v in props]}


HIDE = {"Time": True, "__name__": True, "instance": True, "job": True}
ONLINE = [{"type": "value", "options": {"0": {"text": "offline", "color": "#C4162A", "index": 0},
                                        "1": {"text": "online", "color": "#37872D", "index": 1}}}]


def datasource_variable():
    return {"name": "datasource", "label": "Data source", "type": "datasource", "query": "prometheus",
            "current": {}, "hide": 0, "includeAll": False, "multi": False, "options": [], "refresh": 1,
            "regex": "", "skipUrlSync": False}


def query_variable(name, label, query):
    """Multi-select variable over label values; All (the default) matches every value."""
    return {"current": {"selected": True, "text": ["All"], "value": ["$__all"]},
            "datasource": DS, "definition": query, "hide": 0, "includeAll": True, "allValue": ".*", "multi": True,
            "name": name, "label": label, "options": [],
            "query": {"query": query, "refId": "StandardVariableQuery"},
            "refresh": 2, "regex": "", "skipUrlSync": False, "sort": 1, "type": "query"}


def save(path, title, uid, description, tags, variables, time_from="now-6h"):
    dash = {
        "annotations": {"list": []}, "editable": True, "fiscalYearStartMonth": 0, "graphTooltip": 1, "id": None,
        "links": [], "liveNow": False, "refresh": "1m", "schemaVersion": 38, "style": "dark",
        "tags": tags, "templating": {"list": [datasource_variable()] + variables},
        "time": {"from": time_from, "to": "now"}, "timepicker": {}, "timezone": "browser",
        "title": title, "uid": uid, "version": 1, "description": description, "panels": panels}
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(dash, f, ensure_ascii=False, indent=2)
        f.write("\n")
    print(os.path.relpath(path, ROOT), "panels:", len(panels))
