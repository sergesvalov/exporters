# Weather exporter

Prometheus exporter for the weather at one place, Paphos (Cyprus) by default. It combines free
sources that need no API key or account:

| Source | What | Default poll |
|--------|------|--------------|
| `forecast`: [Open-Meteo](https://open-meteo.com) forecast API | Current conditions (model data, 15-minute steps), the next 48 hours, the next 7 days, sunrise and sunset | 15 min |
| `lessons`: Open-Meteo previous runs API, the METAR archive of Iowa State University and SYNOP from ogimet.com | What was forecast for tomorrow and what came, over 120 days, for the [engine](#engine): `own`, `chance`, `rain_check` and `snow_check` | 24 h |
| `air_quality`: Open-Meteo air quality API | European AQI, PM10, PM2.5, Saharan dust, ozone, NO2 | 1 h |
| `metar`: METAR of a nearby airport ([aviationweather.gov](https://aviationweather.gov/data/api/)) | What the instruments measure: temperature, dew point, wind, pressure, visibility, clouds | 10 min |
| `official`: [WMO World Weather](https://worldweather.wmo.int) | The official forecast of the national weather service (for Cyprus: the Department of Meteorology) | 1 h |
| `warnings`: [MeteoAlarm](https://meteoalarm.org) | Official yellow / orange / red weather warnings of one country | 15 min |

Other sources are used only by the [JSON for apps](#json-for-apps), and only for places that name them:

| Source | What |
|--------|------|
| [KKTC Meteoroloji Dairesi](http://kktcmeteor.org/) | Northern Cyprus: station readings, three-day forecast, warnings |
| [Roshydromet](https://meteoinfo.ru/) | Moscow: warnings |
| [Department of Labour Inspection](https://www.airquality.dli.mlsi.gov.cy/) | Cyprus: measured air quality |
| [air.gov.ge](https://air.gov.ge/), National Environmental Agency | Georgia: measured air quality |
| [airquality.am](https://airquality.am/en/open-data/api) | Armenia: measured particles, the mean of the sensors of a city |
| [SILAM](https://silam.fmi.fi/), Finnish Meteorological Institute | Air quality model for Europe |
| [MyMemory](https://mymemory.translated.net/) | Machine translation of the warnings |

Model and station readings share metric names and differ by the `source` label (`model` /
`station`), so the two fit on one graph: the model describes the grid cell around the place, the
station is a real thermometer, usually at an airport a few kilometres away.

Only the Python standard library is used, so the image is plain `python:3.15-alpine`.

## Run

Every setting is optional; for another place copy `.env.example` to `.env` and set at least
`LOCATION_NAME`, `LATITUDE`, `LONGITUDE` and `TIMEZONE`. Then:

```sh
docker compose up -d --build
curl -s localhost:9878/metrics | grep ^weather_
```

Without Docker (Python 3.10+):

```sh
LOCATION_NAME=Paphos python weather_exporter.py
```

## Configuration

All settings are environment variables. They can also come from a JSON file named by
`CONFIG_FILE`, with the same names in lower case; environment variables win.

| Variable | Default | Meaning |
|----------|---------|---------|
| `PORT` | `9878` | Port of `/metrics`, `/api/weather` and `/health`. |
| `LISTEN_ADDRESS` | `0.0.0.0` | Address to listen on. |
| `LOCATION_NAME` | `Paphos` | Value of the `location` label on every series. |
| `LATITUDE`, `LONGITUDE` | `34.7754`, `32.4245` | The place, for Open-Meteo. |
| `TIMEZONE` | `Asia/Nicosia` | Time zone of the daily forecast (where a day starts and ends). |
| `FORECAST_DAYS` | `7` | Days of the daily forecast (1-16). |
| `FORECAST_HOURS` | `48` | Hours of the hourly forecast (1-168). |
| `AIR_QUALITY` | `on` | `off` turns the air quality source off. |
| `AIR_STATION` | | Name of a [Cyprus air quality station](https://www.airquality.dli.mlsi.gov.cy/), such as `Paphos - Traffic Station`; empty = none. Only in the JSON. |
| `METAR_STATION` | `LCPH` | ICAO code of the airport whose METAR to read; `off` = none. |
| `WMO_CITY_ID` | `1442` | City of the official forecast: the number in its page address on worldweather.wmo.int; `off` = none. |
| `METEOALARM_COUNTRY` | `cyprus` | Country feed of MeteoAlarm (`feeds.meteoalarm.org/feeds/meteoalarm-legacy-atom-<country>`); `off` = none. |
| `METEOALARM_AREAS` | empty (all) | Areas of that country to keep, comma-separated, as in the feed's `cap:areaDesc`. |
| `FORECAST_SECONDS`, `AIR_QUALITY_SECONDS`, `METAR_SECONDS`, `OFFICIAL_SECONDS`, `WARNINGS_SECONDS` | `900`, `3600`, `1200`, `3600`, `900` | Poll interval of each source, seconds (minimum 60). |
| `DATA_DIR` | empty | A folder for the [archive](#archive). Empty = nothing is written and nothing is learnt. |
| `ARCHIVE_PLACES`, `ARCHIVE_YEARS` | empty, `2` | Ids of the places whose past years go to the archive, and how many full years. |
| `RADAR` | `false` | Follow the rain over Cyprus by its two [radars](#rain-radar). Needs `DATA_DIR`. |
| `GAUGES` | `false` | Collect the [automatic stations](#automatic-stations-of-cyprus) of the Department of Meteorology of Cyprus. |
| `IDLE_SECONDS` | `0` | Poll interval of the places nobody uses, see [Load on the sources](#load-on-the-sources); `0` = every place is polled at the normal pace. |
| `SEA` | `false` | The place is on the coast: adds `sea` to `/api/weather` (Open-Meteo Marine). In `PLACES` it is `sea: true`; `sea_point: [latitude, longitude]` names the point in the sea when the nearest cell is behind a cape or on another coast. |
| `STATIONS` | empty | Weather stations for `/api/weather`, see [JSON for apps](#json-for-apps). |
| `PLACES` | empty | Other places for `/api/weather`, see [JSON for apps](#json-for-apps). |
| `REQUEST_TIMEOUT` | `20` | Request timeout, seconds. |

Each source keeps its last good data; a source that fails is retried after 5 minutes, then twice as rarely each time up to its interval, and its data
is dropped from `/metrics` after three of its intervals without success. `/health` returns 200
while the forecast source is fresh; the others have their own `weather_source_up`. With the
defaults and one place the exporter makes about 250 requests a day.

## Load on the sources

What the services ask for (read on 2026-12-26):

| Source | Rule | Here |
|---|---|---|
| [Open-Meteo](https://open-meteo.com/en/terms) | Free for non-commercial use: under 10 000 calls a day, 5 000 an hour, 600 a minute for an address; misuse is blocked without notice. A request for more than 10 variables is [several calls](https://open-meteo.com/en/pricing): the forecast is 3.6, the air 2.3. | What a request costs is counted, not the requests. |
| [aviationweather.gov](https://aviationweather.gov/data/api/) | At most 100 requests a minute, an own User-Agent; most reports come once an hour. | One request for the stations of a country, every 20 minutes. |
| [Iowa Environmental Mesonet](https://mesonet.agron.iastate.edu/request/download.phtml) (METAR archive) | Quick requests one after another get `429`. | Once a day for an airport, one at a time with a pause; 120 days the first time, then a week. |
| [ogimet.com](https://www.ogimet.com/getsynop_help.phtml.en) | "Please, don't abuse"; its `robots.txt` closes the site to crawlers, the documented `getsynop` is offered for programs. | One request for a block of station numbers, once an hour, only for the countries in use. |
| [Cyprus air quality](https://www.airquality.dli.mlsi.gov.cy/robots.txt) | `Crawl-delay: 10`. | One page for all stations, every 30 minutes. |
| [Department of Meteorology of Cyprus](https://www.dom.org.cy/AWS/OpenData/CyDoM.xml) (automatic stations) | An open file, renewed every ten minutes; no limit is stated. | One request in ten minutes. After a failure 20, 40 minutes and so on up to 6 hours; after a refusal 6 hours at once. |
| [FMI](https://en.ilmatieteenlaitos.fi/open-data-manual-fmi-wfs-services) (SILAM) | 20 000 downloads a day for its open data service; the THREDDS server states no limit. | Every 6 hours. |
| [MyMemory](https://mymemory.translated.net/doc/usagelimits.php) | 5 000 characters a day. | Every text is translated once. |
| MeteoAlarm, WMO, IMS, meteoinfo.ru, kktcmeteor.org | No limit found on the pages read; our own ceiling is 60 requests a minute and 1 000 a day. | One feed or page for all places of a source, every 15 to 60 minutes. |

A quarter of every limit is kept in reserve: past 75 % nothing is asked until the window moves on, past 40 % only the places
in use are served. The readers keep the last data, then see that the source is silent. `weather_quota_used_ratio{host}` is the used share,
`weather_requests_total{host}` counts the requests. The counters live in memory: a restart forgets them.

After `429 Too Many Requests`, or `503` with `Retry-After`, the whole host is left alone as long as it says, two minutes at least; after `401` or `403` for an hour.

Requests to one service go one after another: 0.3 seconds apart to Open-Meteo and for the parts of a radar file, 0.5 to the translator, 2 seconds to the others, up to half as much again at random. A poll comes up to 45 seconds
later than its interval, a random number each time, so that the sources are not asked all at once. A file at a fixed address (feeds, WMO, IMS, the stations of Cyprus) is asked for with `If-None-Match` and
`If-Modified-Since`: an unchanged one is answered `304` without its body. The exporter names itself in `User-Agent`: a service that is unhappy can say so instead of blocking an unknown program.

With `IDLE_SECONDS=86400` only the places with users are polled at the normal pace. The reader says who asks:

- `/api/weather?place=<id>&for=user`: a person. The place, its country's stations and warnings are in use for the next
  three hours; the data are fresh.
- `for=check`: a program that knows of users there. The place stays in use, the models are asked every 6 hours, the instruments normally.
- without `for`: whoever looks at what there is. An unused place is polled once in `IDLE_SECONDS`, and `generated_at` is the
  time of its forecast, so the reader can say how old it is.

The main place follows the same rule. While nobody uses it, `weather_place_active` is 0 and its values are absent from
`/metrics` between the polls; multiply an "old forecast" alert by it.

## Automatic stations of Cyprus

With `GAUGES=true` the [open file](https://www.dom.org.cy/AWS/OpenData/CyDoM.xml) of the Department of Meteorology is read: about 54 stations, a reading every ten minutes. The file has no past,
so it is collected all the time, whether somebody looks or not. Copyright: the Department of Meteorology of Cyprus; name it where the numbers are shown.

- `/api/gauges`: `readings` of the last three hours, `station`, `time`, `temperature`, `humidity`, `rain` (mm in ten minutes), `wind_speed` (m/s, 10 m), `wind_direction`, `pressure` (sea level), `snow_depth` (cm). The reader stores them.
- `gauge` of a place in `PLACES` names its station: `/api/weather` then has `town`, its last reading, or `null` when it is older than 45 minutes or 10 degrees away from the forecast.

## Archive

With `DATA_DIR` the past is fetched once and then read from the files (gzip JSON):

- `stations/<station>.json.gz`: every METAR or SYNOP (`metar`, UTC time -> temperature and phenomena), what the models promised a day before and the chance of rain (`forecast`, local hour).
  120 days the first time, then the last week once a day; nothing is thrown away. `own`, `chance`, `rain_check` and `snow_check` are computed from here, also when the sources are silent.
- `years/<place>/<year>.json.gz`: `ARCHIVE_YEARS` full past years of `ARCHIVE_PLACES` by the hour from the [Open-Meteo archive](https://open-meteo.com/en/docs/historical-weather-api) (reanalysis, not
  station readings): temperature, humidity, precipitation, weather code, clouds, wind and gusts. A year costs 26 calls, one is asked a minute and only while less than
  30 % of the limit is used. A new year is added a week after its end.

## Files

All of them lie in one folder; only the standard library is needed.

| File | What is in it |
|---|---|
| `weather_exporter.py` | which sources are asked and when, `/api/weather`, `/metrics` |
| `weather_common.py` | settings, addresses, the pace and the limits of the requests, files on the disk |
| `weather_forecast.py` | Open-Meteo, ensembles, our own forecast with what has been learnt |
| `weather_services.py` | national services, airports, stations, air quality networks |
| `weather_radar.py` | the radars of Cyprus |
| `weather_engine.py` | learning, a process of its own |
| `weather_school.py`, `weather_school.json` | the neural network and what it was taught; `tools/teach_school.py` teaches it |

## Engine

`weather_engine.py` is a process of its own: it learns, the exporter collects and applies. It never goes to the internet (run it with `network_mode: none`), reads `DATA_DIR` and writes the SQLite
database `DATA_DIR/engine/engine.db`: `taught` (what the exporter applies), `hours` (what was forecast for an hour the day before and what was measured, never thrown away) and `nights` (how wrong
everybody was). It learns after a start, every night at 4 and when a new station has come; the radar rule and the map of the hills every 6 hours. When it stops, the last lessons stay in use.

- The usual mistakes of the models, the chances of rain and snow, how long a mistake of now lasts, the radar rule: as described in the other sections.
- **The correction of the hours.** A linear model (ridge) for all stations together and one for each, their mean. It sees how far every model is from our forecast, how much they disagree, whether it is
  warmer than in the last week, the hour, and what was left of our mistakes in the days before. It is used for a place only after 14 nights of its own and while it has been wrong by at least
  2 % less than our forecast without it in the last five weeks, every week told by what was known before it. Otherwise it is off, by itself.
- 20 stations, 30 December 2026, temperature by the hour a day ahead: Open-Meteo 1.17°, ours 0.93°, with the engine 0.90°.

### School

`weather_school.py` is the neural network: one layer, plain Python, taught once on years of forecasts and shipped as `weather_school.json` (15 airports, 140 KB). It corrects two things:

- the temperature of an hour: two networks of 16 neurons for each airport; the mean with the linear engine goes through the same gate as before.
  In Cyprus they also look at the sky of Open-Meteo for the hour (humidity, cloud, wind, pressure, radiation), at the height of the sun and the length of the day: a clear calm night cools more than a
  windy one. When the sky is not known, the linear engine works alone;
- the chance of rain of a day (`chances.net`): three networks of 10 neurons for 14 airports, from the amounts of six models and the season. The mean with the chance people would see otherwise is used
  where it was at least 5 % better (Brier) on the last days of the airport itself.

Every night the engine decides where it helps. Without the file or for another airport everything works as before.

**What it was taught on.** Past forecasts and the sky: weather data by [Open-Meteo.com](https://open-meteo.com/), [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). What was measured: airport METAR from the archive of the
[Iowa Environmental Mesonet](https://mesonet.agron.iastate.edu/) of Iowa State University. The data was changed: matched by the hour and turned into the weights of `weather_school.json`. No private sensors are in it.

Taught until 31 August 2026 and checked on the 35 days to 30 December 2026, mean mistake a day ahead, 15 airports: Open-Meteo 1.20°, ours 0.99°, linear engine 0.95°, with the network 0.93°. The four airports of Cyprus: 1.29°, 1.06°, 1.03°, 1.00° without the sky and 0.97° with it, better at each of them. Rain, three
half-years it had not seen: the Brier score is 10–12 % lower.

To teach it again, about once a year (needs numpy; leave the last four months out, the engine checks the network on them):

```sh
python tools/teach_school.py fetch school --config config.json --since 2024-03-01 --until 2027-08-31   # about an hour: one request at a time
python tools/teach_school.py teach school --config config.json --until 2027-08-31                     # less than a minute
```

`GET /api/engine` returns the last night: `at`, `nights` of `needed`, `places`: `open_meteo`, `ours`, `engine` (mean mistakes, °C), `used`, `rain_network` (the network of the rain helps there; its own answer is `daily[].chance_net`), and `week_before`, the same three a week earlier.
Metrics: `weather_engine_last_night_timestamp_seconds`, `weather_forecast_error_degrees{place,by}`.

`GET /api/days?place=<id>` returns what the airport nearby saw on each of the last 120 days: `[lowest, highest, rain or snow, snow]`; 404 = no airport or not read yet.

`GET /api/archive` lists the years of every place, `?place=<id>&year=<year>` returns a year, `?station=<id>` everything of an airport.

## Rain radar

With `RADAR=true` the exporter reads the two radars of the [Department of Meteorology of Cyprus](https://wis2-gdc.weather.gc.ca/collections/wis2-discovery-metadata/items/urn:wmo:md:cy-dom:weather.radar)
(Nata near Paphos, Rizoelia near Larnaca), open data of the WMO (WIS2), marked experimental; name the producer when you show them.

- New files are announced by the public MQTT brokers of the WMO, about a minute before they can be read, so a file is asked for several times.
- Of a file of 30-50 MB one sweep (1.4 degrees) is read with range requests, less than a megabyte. HDF5 is read by a small reader of our own: only what these files use.
- A picture becomes a grid of 2 km. Two pictures in a row give the motion of the rain; when they do not, or disagree with the wind at 700 hPa (Open-Meteo, asked every 3 hours), the wind does. That gives the arrival at every place and airport of Cyprus within 90 minutes.
- Hills and masts answer a radar on dry days too: near Paphos they looked like a rain 21 km away. A cell that is "wet" in 5 % of the pictures without rain, on two days at least, is left out (`echoes`, learnt every 6 hours from the last 30 days). The kept pictures stay as they came, the maps of such cells go to `DATA_DIR/radar/echoes.jsonl`, their number is the last value of a row of expectations.
- A place gets the nearest radar; when it has been silent for 40 minutes, the other one, if that covers the place.
- Every picture is read while it rains within 120 km, otherwise one in 15 minutes.

`ends_in`: minutes until the rain over the place is gone for half an hour at least, up to 30; `null` = no end is seen, or the place is farther than 80 km from the radar.
On the rains of 27-30 December 2026 it was dry afterwards in 80 % of the promised cases and in 52 % of the others (cities one by one: 28 of 33). Later pictures keep checking it (`ends`: `said`, `right`);
after 20 promises with less than 60 % right none is given any more.

Expectations and grids are kept in `DATA_DIR/radar` for two years; the rule and `check` use the last 120 days. `GET /api/radar` returns the last state and `check`, the expectations against the METAR of the airports
(`moving_here`: rain within 30 minutes of the picture by its motion; `and_close`: the same and not farther than 15 km): `warnings`, `right`, `rains`, `caught`, `minutes_ahead`.
`rule` is the rule in use: expect the rain `minutes_sooner`, and warn only when it is within `close_km`; a farther one gets 31 `minutes` or more. From ten rains and ten warnings on the exporter picks
every 6 hours the one of nine that caught the most rains while at least every second warning was right.
Ten places, 27-30 December 2026: moving here within 30 minutes 25 % of the warnings came true and 20 rains of 31 were caught; and within 15 km 34 % and 21; within 10 km 33 % and 15.
`?place=<id>` returns one place: `time`, `dbz`, `minutes` (0 = it rains, null = not expected), `nearest_km`, `ends_in`. Metrics: `weather_radar_last_picture_timestamp_seconds{radar}`, `weather_radar_errors_total{radar}`.

## Metrics

Every series has the label `location`. Units are SI: degrees Celsius, metres per second, metres,
hPa, mm, ratios 0-1, Unix timestamps in seconds.

Current conditions, `source="model"` (Open-Meteo) and `source="station"` (METAR):

| Metric | Sources | Meaning |
|--------|---------|---------|
| `weather_temperature_celsius` | both | Air temperature at 2 m. |
| `weather_dew_point_celsius` | both | Dew point. |
| `weather_relative_humidity_ratio` | both | Relative humidity; the station value is computed from temperature and dew point. |
| `weather_pressure_msl_hpa` | both | Pressure at mean sea level. |
| `weather_wind_speed_meters_per_second`, `weather_wind_gust_meters_per_second`, `weather_wind_direction_degrees` | both | Wind at 10 m; gusts only when the station reports them, no direction for variable wind. |
| `weather_cloud_cover_ratio` | both | Cloud cover; the station reports the densest layer in oktas / 8. |
| `weather_observation_timestamp_seconds` | both | Time the values are valid for. |
| `weather_apparent_temperature_celsius`, `weather_precipitation_mm`, `weather_code`, `weather_uv_index`, `weather_is_day` | model | Feels-like temperature, precipitation of the current 15 minutes, [WMO weather code](https://open-meteo.com/en/docs#weather_variable_documentation), UV index, daylight. |
| `weather_visibility_meters`, `weather_cloud_ceiling_meters` | station | Visibility (10000 = 10 km or more); height of the lowest broken or overcast layer. |
| `weather_metar_info` | station | Always 1; labels `station`, `name`, `weather` (present weather, e.g. `-SHRA`), `raw` (the METAR text). |

Forecast (Open-Meteo):

| Metric | Labels | Meaning |
|--------|--------|---------|
| `weather_forecast_hourly_{temperature_celsius,precipitation_mm,precipitation_probability_ratio,wind_gust_meters_per_second}` | `hours_ahead` (0 = current hour) | Hourly forecast. |
| `weather_forecast_daily_{temperature_max_celsius,temperature_min_celsius,precipitation_mm,precipitation_probability_ratio,wind_speed_max_meters_per_second,wind_gust_max_meters_per_second,uv_index_max,code,daylight_seconds}` | `day` (0 = today) | Daily forecast. |
| `weather_sunrise_timestamp_seconds`, `weather_sunset_timestamp_seconds` | `day` | Sunrise and sunset. |

Air quality (Open-Meteo, model): `weather_air_quality_index{scale="european"}` (0-20 good,
20-40 fair, 40-60 moderate, 60-80 poor, 80-100 very poor, 100+ extremely poor),
`weather_air_{pm10,pm2_5,dust,ozone,nitrogen_dioxide}_micrograms_per_cubic_meter`,
`weather_air_aerosol_optical_depth`.

Official forecast (WMO): `weather_official_forecast_temperature_{max,min}_celsius{day}`,
`weather_official_forecast_info{day,date,weather,station}` (always 1),
`weather_official_forecast_issued_timestamp_seconds`.

Warnings (MeteoAlarm): `weather_warning{area,level,type}` (1 in force now, 0 announced for later;
expired warnings disappear), `weather_warning_onset_timestamp_seconds` and
`weather_warning_expires_timestamp_seconds` with the same labels, and `weather_warning_max_level`
(0 none, 1 yellow, 2 orange, 3 red), always present.

Exporter: `weather_up` (1 while the forecast is fresh) and, per `source`, `weather_source_up`,
`weather_source_last_success_timestamp_seconds`, `weather_source_errors_total`,
`weather_source_poll_duration_seconds`, `weather_source_interval_seconds`. For all places, the main one too:
`weather_place_source_silent_seconds{country,place,source}`, the time since the source began to fail for
that place, 0 while it answers; only the places in use are listed (`country` is the prefix of the place id, `cy` without one). Alert on
`min by (country, source)` to hear about a dead source and not about one airport closed for the night.

## JSON for apps

`GET /api/weather` returns everything as one JSON document, for a phone app or a widget: `current`
(with `temperature_change_15m`), `hourly`, `daily`, `station`, `air`, `official`, `warnings` and
`sources` (state of each source). Units are degrees Celsius, metres per second, mm, hPa, percent
(0-100) and Unix seconds; `date` is a local date. A source without fresh data is `null`, so "no
warnings" (`[]`) differs from "warnings unknown" (`null`). Without a fresh forecast the answer is
503. The document is rebuilt at most every 30 seconds.

Warnings concern the whole island, so with `PLACES` every place gets those of both services (`service` is `meteoalarm`
or `kktc`), and `warning_sources` says which services have fresh data.

`PLACES` adds other places: a JSON list (or `places` in the config file) of objects with `id`,
`name`, `latitude`, `longitude` and optional `region`, `metar`, `wmo_city`, `learn` (the id of the station whose thermometer corrects the forecast; by default the
nearest airport within 20 km, then the nearest SYNOP station). For Northern Cyprus
`timezone` is needed outside the main time zone. For Russia `roshydromet_area` (`Москва`) replaces the Cypriot warnings by those of
[Roshydromet](https://meteoinfo.ru/). For Georgia `georgia_station` is the station code of [air.gov.ge](https://air.gov.ge/) (`air_station` is then its name for the
reader), and `warnings: "off"` turns the Cypriot warnings off: `warnings` is `null`, `warning_sources` is empty.
For Armenia `armenia_city` is the slug of a city of [airquality.am](https://airquality.am/en/open-data/api), whose API asks to be cited; the reading
has `network: true`: such sensors do not tell smoke from dust. An official forecast older than two days is `null`.
For Israel `ims_city` is the English name in the XML forecasts of the [Israel Meteorological Service](https://ims.gov.il/en/CurrentDataXML) (the daily
one for 15 cities; for smaller towns the days are made of its forecast for 02, 08, 14 and 20 o'clock) and `ims_areas` lists its warning areas in
MeteoAlarm (`Zevulun Valley`), which replace the Cypriot warnings. `kktc_station` and `kktc_forecast` name a row in the station and three-day forecast tables of the
[KKTC Meteoroloji Dairesi](http://kktcmeteor.org/). Then
`STATIONS` (`stations`) lists instruments: `id` (an ICAO code, read as METAR, or a five-digit WMO number, read as SYNOP from
ogimet.com), `name`, `latitude`, `longitude` and `country` (the two-letter prefix of place ids, empty for Cyprus). Every document
then has `stations`: the latest temperature of each of them, `near: true` within 80 km; only the stations of the place's country are listed. The reader
picks the nearest one itself, so nobody's location has to be sent here.

`/api/weather?place=<id>` answers for that place and every document lists them all in `places`. Other
places are fetched only when somebody asks, the forecast at most every 30 minutes; they have no metrics.
An unknown place is 404.

`GET /api/history[?place=<id>]` returns the last seven full days and today so far by the hour, oldest first: `hours` with
`time`, `date`, `temperature`, `humidity`, `precipitation`, `wind_speed`, `wind_gust`, `aqi` and `dust`. This is the
Open-Meteo model for the point, not station readings. It is fetched only when somebody asks, at most every 10 minutes per
place; nothing is stored. 503 when the source does not answer.

Northern warnings come in Turkish, those of Moscow in Russian; `text_ru`, `text_en` and `text_el` are their machine translations by [MyMemory](https://mymemory.translated.net/) (only that public
text is sent, each one once), `null` when it does not answer. Turkish names of Cypriot towns are replaced by the usual ones
before translation (`Girne` is Kyrenia, Кирения, Κερύνεια); Trikomo stays «Искеле» in Russian.

`minutes` is precipitation for the next hours by 15 minutes (`time` is the start, mm in the quarter, weather `code`). Outside
Central Europe and North America Open-Meteo interpolates it from hourly models, so it is an estimate, not a radar.
`sea` is the nearest sea cell by the hour (`wave`, metres, and water `temperature`) for places marked `sea: true`, else
`null`. `air.hours` has `aqi`, `dust` and the `pollen` in the air for the next 48 hours at most.

`ensemble`: the chance of rain by the members of two ensembles, ECMWF (51) and ICON (40), twice a day, collected only to be compared with `precipitation_probability`: `time`, `hours`
(24 or 6, local time), `ecmwf` and `icon` (% of the members with 0.2 mm or more), `ecmwf_1mm` and `icon_1mm`. Periods that have begun are left out. A request costs 9.1 calls.

`spread` tells how far three models (ECMWF, GFS, ICON) disagree about the highest temperature of today and the next three days: `date`,
`low`, `high` and `sure`, which is `false` from 4° on. Their usual difference at the place over the week before does not count. Asked every six hours.

`own` is our forecast of the temperature for a place with a thermometer of its country within 20 km: ECMWF, GFS, ICON and the best match of Open-Meteo, with ECMWF AIFS and UKMO where they
help, each without its usual mistake of the last 30 days and weighted by how steady it has been. `list` has the lowest and highest of the days, `hours` the temperature by the hour, corrected
for the hour of the day (`[]` = no better than Open-Meteo by the hour). `station` is the thermometer, `days` how many past days it was checked on, `error` and `open_meteo` the mean mistakes for tomorrow
in °C, both at the station itself. Every day is checked only by what was known before it. `null` = no station, fewer than 30 checked days, or not better than Open-Meteo by a tenth.

The mistake the thermometer shows now is taken off the next six hours too, less with every hour, where the past has shown that this helps: in `own.hours`, or, when there are none, in
`near` (`station`, `hours`), which has only these hours. Without a report of the station neither is changed.

`chance` of an hour and of the next four days is how often, %, the airport within 30 km reported rain when the model gave such a `precipitation_probability`; `chance_half` of an hour is the same for half a day whose
wettest hour is this one. `null` = no airport, too few days, or counting has not been better than the model itself. The `chance` of a day comes from the mean amount of rain of six models where that has been better still. For "take an umbrella" use the probability of the model: a rainy day rarely has a certain hour.

An hour is named by its start: `time` 14:00 is 14:00-15:00. Open-Meteo stamps precipitation, its chance, snowfall and gusts with the end of the hour, so they are moved by one hour, in the metrics and in the history too.
`snow_before` is the snow of the last 12 hours, cm, and `thaw_before` whether it was wet above zero in the last 18; `snowfall` of an hour and of a day is in cm, `snow_depth` in m.
`flat` is how warm a flat without heating is, °C: `day` in the middle of this day, `morning` at the next 8:00, by the mean temperature outside of 72 hours (`FLAT_SLOPE`, `FLAT_BASE`; two rooms in Paphos, two winters). `null` = not in Cyprus or hours are missing.
`snow_check` is the same as `rain_check` for days with 1 cm of snow or more, only when a model promises it; compared with SN, SG and PL in the METAR.

`rain_check` tells for the next days how many models (`models` of `of`) promise 1 mm or more, and on how many of the past days with the same number
(`came` of `days`) the airport reported rain or snow; the days with fewer than ten such cases are left out.

`station` has `weather`, the phenomena in METAR letters (`-RA`, `TSRA`, empty = none), of synoptic stations and of the Northern Cyprus ones too.

`dust_waves` of a model are the spells with 150 µg/m³ of dust or more (`start`, `end`, `peak`; `null` = outside the series), of
`air_station` the measured ones, PM10 of 120 or more, kept in memory for three days.

`air_silam` is [SILAM](https://silam.fmi.fi/) of the Finnish Meteorological Institute (0.1° over Europe up to 45° E, its global run of 0.2° elsewhere, no key), index counted here.
Outside the European grids `air` is the global CAMS model and `air_global` is `null`; `air_models` of a place in `places` lists
the models it has (`europe`, `silam`, `global`).
`air` is the European model (CAMS regional ensemble of the EU's Copernicus programme, 0.1°), `air_global` the CAMS global
model (0.4°, no pollen), both through Open-Meteo; `air_station` is measured: PM2.5, PM10,
ozone, NO2 and SO2 of the reference station named by `air_station` of the place (or `AIR_STATION`), with its `time`. The
station values are hourly and not yet validated by the Department of Labour Inspection, which runs the stations. `aqi` is
the European Air Quality Index with the 2025 bands in both, so they can be compared. It is `null` when the last
measurement is older than 3 hours. One page is read for all stations, at most every half an hour.

The Georgian portal publishes means: particles of 24 hours, ozone of 8 hours, NO2 and SO2 of the hour. Such a station has
`daily_mean: true`, no `dust_waves`, and the `time` of its last measurement.

## Grafana dashboard

[`grafana/weather.json`](grafana/weather.json), "Weather": now (model against station), warnings, air quality, the next 48 hours, the next days (model and official forecast) and history.

Import it in Grafana: **Dashboards → New → Import → Upload dashboard JSON file**, then pick your
Prometheus data source. Or download it directly:

```sh
curl -fsSLO https://raw.githubusercontent.com/sergesvalov/exporters/main/weather-exporter/grafana/weather.json
```

The data source and the place (`Location`) are dashboard variables, so the file also works as is
with Grafana file provisioning and with several exporters for different places.

## Prometheus

```yaml
scrape_configs:
  - job_name: weather
    scrape_interval: 60s
    static_configs:
      - targets: ["weather-exporter:9878"]
```

Example alerts:

```yaml
groups:
  - name: weather
    rules:
      - alert: WeatherWarning
        expr: weather_warning_max_level >= 2
        annotations:
          summary: "Orange or red weather warning in force for {{ $labels.location }}"
      - alert: WeatherExporterDown
        expr: weather_up == 0
        for: 1h
        annotations:
          summary: The weather forecast has not been read for an hour
```

## Tests

```sh
python -m unittest discover -s tests -v
```

The tests use real responses of every source saved in `tests/` (the warnings feed has entries from
Greece: Cyprus had none that day) and do not call the network.
