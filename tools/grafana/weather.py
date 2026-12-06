#!/usr/bin/env python3
"""Generates the Grafana dashboard "Weather" for weather-exporter.

    python tools/grafana/weather.py     # rewrites weather-exporter/grafana/weather.json

Metrics: weather-exporter/README.md. Shared helpers: dashgen.py.
"""
import os
import sys

from dashgen import *  # noqa: F401,F403  (panels, y, row, stat, ts, table, col, constants)

OUT = os.path.join(ROOT, "weather-exporter", "grafana", "weather.json")
LOC = 'location=~"$location"'
M = f'{{{LOC},source="model"}}'
S = f'{{{LOC},source="station"}}'
L = f'{{{LOC}}}'

# WMO weather codes (Open-Meteo, weather_code).
CODES = {0: "clear", 1: "mainly clear", 2: "partly cloudy", 3: "overcast", 45: "fog",
         48: "rime fog", 51: "light drizzle", 53: "drizzle", 55: "dense drizzle", 56: "freezing drizzle",
         57: "freezing drizzle", 61: "light rain", 63: "rain", 65: "heavy rain", 66: "freezing rain",
         67: "freezing rain", 71: "light snow", 73: "snow", 75: "heavy snow", 77: "snow grains",
         80: "light showers", 81: "showers", 82: "violent showers", 85: "snow showers", 86: "heavy snow showers",
         95: "thunderstorm", 96: "thunderstorm, hail", 99: "heavy thunderstorm, hail"}
CODE_MAP = [{"type": "value", "options": {str(k): {"text": v, "index": i} for i, (k, v) in enumerate(CODES.items())}}]
LEVEL_MAP = [{"type": "value", "options": {"0": {"text": "none", "color": "green"}, "1": {"text": "yellow", "color": "yellow"},
                                           "2": {"text": "orange", "color": "orange"}, "3": {"text": "red", "color": "red"}}}]
LEVEL_STEPS = [{"color": "green", "value": None}, {"color": "yellow", "value": 1}, {"color": "orange", "value": 2},
               {"color": "red", "value": 3}]
# European AQI: 0-20 good, 20-40 fair, 40-60 moderate, 60-80 poor, 80-100 very poor.
AQI_STEPS = [{"color": "green", "value": None}, {"color": "#8AB8FF", "value": 20}, {"color": "yellow", "value": 40},
             {"color": "orange", "value": 60}, {"color": "red", "value": 80}, {"color": "purple", "value": 100}]
UV_STEPS = [{"color": "green", "value": None}, {"color": "yellow", "value": 3}, {"color": "orange", "value": 6},
            {"color": "red", "value": 8}, {"color": "purple", "value": 11}]
TEMP_STEPS = [{"color": "blue", "value": None}, {"color": "#8AB8FF", "value": 5}, {"color": "green", "value": 15},
              {"color": "yellow", "value": 25}, {"color": "orange", "value": 30}, {"color": "red", "value": 35}]
DAY_MAP = [{"type": "value", "options": {"0": {"text": "today", "index": 0}, "1": {"text": "tomorrow", "index": 1},
                                         **{str(d): {"text": f"in {d} days", "index": d} for d in range(2, 16)}}}]
SOURCE_NAMES = {"forecast": "Open-Meteo forecast", "air_quality": "Open-Meteo air quality", "metar": "airport METAR",
                "official": "official forecast (WMO)", "warnings": "MeteoAlarm warnings"}


def barchart(title, targets, x, w, h, unit="none", desc="", stack=False, overrides=None, decimals=None):
    """Bars by hours ahead: the hours_ahead label (a string) is converted to a number and sorted."""
    d = {"unit": unit, "color": {"mode": "palette-classic"}, "custom": {"fillOpacity": 70, "lineWidth": 1}}
    if decimals is not None:
        d["decimals"] = decimals
    panels.append({
        "type": "barchart", "title": title, "id": nid(), "datasource": DS, "description": desc,
        "gridPos": {"h": h, "w": w, "x": x, "y": y[0]},
        "fieldConfig": {"defaults": d, "overrides": overrides or []},
        "options": {"xField": "hours_ahead", "orientation": "vertical", "stacking": "normal" if stack else "none",
                    "showValue": "never", "barWidth": 0.8, "groupWidth": 0.8, "xTickLabelSpacing": 100,
                    "legend": {"showLegend": True, "displayMode": "list", "placement": "bottom"},
                    "tooltip": {"mode": "multi", "sort": "none"}},
        "targets": targets,
        "transformations": [
            {"id": "joinByField", "options": {"byField": "hours_ahead", "mode": "outer"}},
            {"id": "convertFieldType", "options": {"conversions": [{"targetField": "hours_ahead", "destinationType": "number"}]}},
            {"id": "sortBy", "options": {"sort": [{"field": "hours_ahead"}]}},
            {"id": "organize", "options": {"excludeByName": {"Time": True, "Time 1": True, "Time 2": True}}}]})


def hourly(metric, legend, ref):
    t = tgt(f"max by (hours_ahead) (weather_forecast_hourly_{metric}{L})", legend, instant=True, ref=ref, fmt="table")
    return t


# --- Now ----------------------------------------------------------------------------
row("Now")
stat("Temperature (model)", f"weather_temperature_celsius{M}", 0, 3, unit="celsius", decimals=1, steps=TEMP_STEPS,
     desc="Open-Meteo for the place, updated every 15 minutes")
stat("Airport (measured)", f"weather_temperature_celsius{S}", 3, 3, unit="celsius", decimals=0, steps=TEMP_STEPS,
     desc="METAR of the airport weather station: a real thermometer, usually a few kilometres away, "
          "every 30-60 minutes; whole degrees")
stat("Feels like", f"weather_apparent_temperature_celsius{M}", 6, 3, unit="celsius", decimals=1, steps=TEMP_STEPS,
     desc="With wind and humidity (model)")
stat("Weather", f"weather_code{M}", 9, 3, mappings=CODE_MAP, desc="WMO weather code from the model")
stat("Humidity", f"weather_relative_humidity_ratio{M}", 12, 2, unit="percentunit", decimals=0)
stat("Wind, m/s", f"weather_wind_speed_meters_per_second{M}", 14, 2, decimals=1,
     desc="Mean wind at 10 m (model); gusts on the graph below")
stat("Gusts, m/s", f"weather_wind_gust_meters_per_second{M}", 16, 2, decimals=1,
     steps=[{"color": "green", "value": None}, {"color": "yellow", "value": 10}, {"color": "orange", "value": 15},
            {"color": "red", "value": 20}])
stat("Pressure", f"weather_pressure_msl_hpa{M}", 18, 3, unit="pressurehpa", decimals=0,
     desc="Reduced to mean sea level")
stat("Warning", f"weather_warning_max_level{L}", 21, 3, mappings=LEVEL_MAP, steps=LEVEL_STEPS,
     desc="Highest level of the official warnings in force (MeteoAlarm, the national weather service); "
          "the list is in the table below")
y[0] += 4
stat("Air quality", f"weather_air_quality_index{L}", 0, 3, steps=AQI_STEPS, decimals=0,
     desc="European AQI (CAMS model): below 20 good, 20-40 fair, 40-60 moderate, 60-80 poor, "
          "80-100 very poor, above extremely poor")
stat("PM2.5, µg/m³", f"weather_air_pm2_5_micrograms_per_cubic_meter{L}", 3, 3, decimals=1,
     steps=[{"color": "green", "value": None}, {"color": "yellow", "value": 15}, {"color": "orange", "value": 25},
            {"color": "red", "value": 50}])
stat("Dust, µg/m³", f"weather_air_dust_micrograms_per_cubic_meter{L}", 6, 3, decimals=0,
     steps=[{"color": "green", "value": None}, {"color": "yellow", "value": 50}, {"color": "orange", "value": 100},
            {"color": "red", "value": 200}],
     desc="Saharan dust near the ground: hundreds of µg/m³ on dusty days in the Eastern Mediterranean")
stat("UV", f"weather_uv_index{M}", 9, 3, decimals=1, steps=UV_STEPS, desc="UV index now (model)")
stat("Sunrise", f'weather_sunrise_timestamp_seconds{{{LOC},day="0"}} * 1000', 12, 3, unit="dateTimeAsLocalNoDateIfToday")
stat("Sunset", f'weather_sunset_timestamp_seconds{{{LOC},day="0"}} * 1000', 15, 3, unit="dateTimeAsLocalNoDateIfToday")
stat("Daylight", f'weather_forecast_daily_daylight_seconds{{{LOC},day="0"}}', 18, 3, unit="s")
stat("Visibility", f"weather_visibility_meters{S}", 21, 3, unit="lengthm", decimals=0,
     steps=[{"color": "red", "value": None}, {"color": "orange", "value": 1000}, {"color": "yellow", "value": 5000},
            {"color": "green", "value": 10000}],
     desc="From the airport METAR; 10 km means 10 km or more")
y[0] += 4
table("Official warnings",
      [tgt(f"max by (area, level, type) (weather_warning{L})", "", instant=True, ref="A", fmt="table"),
       tgt(f"max by (area, level, type) (weather_warning_onset_timestamp_seconds{L}) * 1000", "", instant=True, ref="B",
           fmt="table"),
       tgt(f"max by (area, level, type) (weather_warning_expires_timestamp_seconds{L}) * 1000", "", instant=True, ref="C",
           fmt="table")],
      0, 12, 5,
      {"excludeByName": HIDE,
       "indexByName": {"level": 0, "type": 1, "area": 2, "Value #A": 3, "Value #B": 4, "Value #C": 5},
       "renameByName": {"level": "Level", "type": "Type", "area": "Area", "Value #A": "In force",
                        "Value #B": "From", "Value #C": "Until"}},
      overrides=[col("Level", ("mappings", [{"type": "value", "options": {
                     "yellow": {"text": "yellow", "color": "yellow"}, "orange": {"text": "orange", "color": "orange"},
                     "red": {"text": "red", "color": "red"}}}]), ("custom.cellOptions", {"type": "color-background"})),
                 col("In force", ("mappings", [{"type": "value", "options": {"0": {"text": "later"},
                                                                             "1": {"text": "now"}}}])),
                 col("From", ("unit", "dateTimeAsLocal")), col("Until", ("unit", "dateTimeAsLocal"))],
      desc="MeteoAlarm: official warnings of the national weather service. Empty: no warnings")
table("Airport: latest METAR",
      [tgt(f"max by (station, weather, raw) (weather_metar_info{L})", "", instant=True, ref="A", fmt="table"),
       tgt(f"(time() - weather_observation_timestamp_seconds{S})", "", instant=True, ref="B", fmt="table")],
      12, 12, 5,
      {"excludeByName": dict(HIDE, **{"Value #A": True, "source": True, "location": True}),
       "indexByName": {"station": 0, "Value #B": 1, "weather": 2, "raw": 3},
       "renameByName": {"station": "Station", "Value #B": "Age", "weather": "Weather", "raw": "Report"}},
      overrides=[col("Age", ("unit", "s"), ("decimals", 0)), col("Station", ("custom.width", 80)),
                 col("Age", ("custom.width", 100)), col("Weather", ("custom.width", 90))],
      desc="The METAR as is. Weather: RA rain, SH showers, TS thunderstorm, DZ drizzle, BR mist, FG fog, "
           "DU/SA dust; - light, + heavy. Clouds: FEW/SCT/BKN/OVC and height in hundreds of feet")
y[0] += 5

# --- Forecast -------------------------------------------------------------------------
row("Forecast")
barchart("Temperature, next 48 hours", [hourly("temperature_celsius", "temperature", "A")], 0, 12, 8, unit="celsius",
         decimals=1, desc="The axis is hours ahead of the current hour (Open-Meteo model)")
barchart("Precipitation, next 48 hours",
         [hourly("precipitation_mm", "precipitation, mm", "A"), hourly("precipitation_probability_ratio", "probability", "B")],
         12, 12, 8, desc="Bars: mm per hour; probability on the right axis",
         overrides=[{"matcher": {"id": "byFrameRefID", "options": "B"},
                     "properties": [{"id": "unit", "value": "percentunit"}, {"id": "max", "value": 1},
                                    {"id": "custom.axisPlacement", "value": "right"}]}])
y[0] += 8


def daily(metric):
    return f"max by (day) (weather_forecast_daily_{metric}{L})"


table("Days",
      [tgt(daily("temperature_max_celsius"), "", instant=True, ref="A", fmt="table"),
       tgt(daily("temperature_min_celsius"), "", instant=True, ref="B", fmt="table"),
       tgt(daily("code"), "", instant=True, ref="C", fmt="table"),
       tgt(daily("precipitation_mm"), "", instant=True, ref="D", fmt="table"),
       tgt(daily("precipitation_probability_ratio"), "", instant=True, ref="E", fmt="table"),
       tgt(daily("wind_gust_max_meters_per_second"), "", instant=True, ref="F", fmt="table"),
       tgt(daily("uv_index_max"), "", instant=True, ref="G", fmt="table"),
       tgt(f"max by (day) (weather_official_forecast_temperature_max_celsius{L})", "", instant=True, ref="H", fmt="table"),
       tgt(f"max by (day) (weather_official_forecast_temperature_min_celsius{L})", "", instant=True, ref="I", fmt="table"),
       tgt(f"max by (day, date, weather) (weather_official_forecast_info{L})", "", instant=True, ref="J", fmt="table")],
      0, 24, 9,
      {"excludeByName": dict(HIDE, **{"Value #J": True}),
       "indexByName": {"day": 0, "date": 1, "Value #C": 2, "Value #A": 3, "Value #B": 4, "Value #D": 5, "Value #E": 6,
                       "Value #F": 7, "Value #G": 8, "weather": 9, "Value #H": 10, "Value #I": 11},
       "renameByName": {"day": "Day", "date": "Date", "Value #C": "Weather (model)", "Value #A": "Max",
                        "Value #B": "Min", "Value #D": "Precip., mm", "Value #E": "Probability",
                        "Value #F": "Gusts, m/s", "Value #G": "UV", "weather": "Official",
                        "Value #H": "Max (official)", "Value #I": "Min (official)"}},
      overrides=[col("Day", ("mappings", DAY_MAP)), col("Weather (model)", ("mappings", CODE_MAP)),
                 col("Max", ("unit", "celsius"), ("decimals", 0)), col("Min", ("unit", "celsius"), ("decimals", 0)),
                 col("Max (official)", ("unit", "celsius")), col("Min (official)", ("unit", "celsius")),
                 col("Probability", ("unit", "percentunit"), ("decimals", 0)), col("Precip., mm", ("decimals", 1)),
                 col("Gusts, m/s", ("decimals", 0)), col("UV", ("decimals", 0)),
                 col("Official", ("custom.width", 160))],
      sort=[{"displayName": "Day", "desc": False}],
      desc="Open-Meteo model for the next days and the official forecast of the national weather service "
           "(through WMO, usually 4 days, issued once a day)")
y[0] += 9

# --- History ---------------------------------------------------------------------------
row("History")
ts("Temperature", [tgt(f"weather_temperature_celsius{M}", "model", ref="A"),
                   tgt(f"weather_temperature_celsius{S}", "airport", ref="B"),
                   tgt(f"weather_dew_point_celsius{S}", "dew point (airport)", ref="C")],
   0, 12, h=8, unit="celsius", decimals=1, legend_calcs=["min", "max", "lastNotNull"])
ts("Wind", [tgt(f"weather_wind_speed_meters_per_second{M}", "wind (model)", ref="A"),
             tgt(f"weather_wind_gust_meters_per_second{M}", "gusts (model)", ref="B"),
             tgt(f"weather_wind_speed_meters_per_second{S}", "wind (airport)", ref="C"),
             tgt(f"weather_wind_gust_meters_per_second{S}", "gusts (airport)", ref="D")],
   12, 12, h=8, unit="velocityms", decimals=1, legend_calcs=["max", "lastNotNull"])
y[0] += 8
ts("Precipitation", [tgt(f"weather_precipitation_mm{M}", "mm per 15 min", ref="A")], 0, 8, h=8, draw="bars", decimals=2,
   desc="Open-Meteo model; daily totals are in the Days table")
ts("Pressure", [tgt(f"weather_pressure_msl_hpa{M}", "model", ref="A"), tgt(f"weather_pressure_msl_hpa{S}", "airport", ref="B")],
   8, 8, h=8, unit="pressurehpa", decimals=0)
ts("Air quality", [tgt(f"weather_air_quality_index{L}", "AQI", ref="A"),
                        tgt(f"weather_air_pm2_5_micrograms_per_cubic_meter{L}", "PM2.5", ref="B"),
                        tgt(f"weather_air_pm10_micrograms_per_cubic_meter{L}", "PM10", ref="C"),
                        tgt(f"weather_air_dust_micrograms_per_cubic_meter{L}", "dust", ref="D")],
   16, 8, h=8, legend_calcs=["max", "lastNotNull"])
y[0] += 8
ts("Clouds and humidity", [tgt(f"weather_cloud_cover_ratio{M}", "clouds (model)", ref="A"),
                              tgt(f"weather_cloud_cover_ratio{S}", "clouds (airport)", ref="B"),
                              tgt(f"weather_relative_humidity_ratio{M}", "humidity (model)", ref="C")],
   0, 12, h=7, unit="percentunit", min_=0, max_=1)
ts("Model minus airport", [tgt(f"weather_temperature_celsius{M} - ignoring(source) weather_temperature_celsius{S}", "°C", ref="A")],
   12, 6, h=7, unit="celsius", decimals=1,
   desc="How much warmer (+) or colder (-) the model for the place is than the airport thermometer")
table("Sources",
      [tgt(f"weather_source_up{L}", "", instant=True, ref="A", fmt="table"),
       tgt(f"time() - weather_source_last_success_timestamp_seconds{L}", "", instant=True, ref="B", fmt="table")],
      18, 6, 7,
      {"excludeByName": dict(HIDE, **{"location": True}), "indexByName": {"source": 0, "Value #A": 1, "Value #B": 2},
       "renameByName": {"source": "Source", "Value #A": "Status", "Value #B": "Updated"}},
      overrides=[col("Source", ("mappings", [{"type": "value", "options": {k: {"text": v} for k, v in SOURCE_NAMES.items()}}])),
                 col("Status", ("mappings", UP_DOWN), ("custom.cellOptions", {"type": "color-text"})),
                 col("Updated", ("unit", "s"), ("decimals", 0))],
      desc="Every source is polled on its own schedule; the data of a failing source is kept for three intervals")
y[0] += 7

save(sys.argv[1] if len(sys.argv) > 1 else OUT, "Weather", "weather-exporter",
     "Weather from weather-exporter (https://github.com/sergesvalov/exporters): Open-Meteo model, airport METAR, "
     "official forecast and warnings, air quality. Generated by tools/grafana/weather.py",
     ["exporters", "weather"], [query_variable("location", "Location", "label_values(weather_up, location)")],
     time_from="now-2d")
