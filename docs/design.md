# Serving Layer Design — Electricity Demand & Weather

Milestone M6 · Build step: [`src/build_serving.py`](../src/build_serving.py) · Checks: [`src/validate.py`](../src/validate.py) ·
Measurements: [`src/measure.py`](../src/measure.py)

> **Who writes what** (delete this box before the final commit). Edit only your own parts; `git pull` before you start
> and again before you push. İrem: §1 and the Open-Meteo part of §3. Tuba: §4 and the EIA part of §3. Esma: §2, §5, §6.

## 1. The questions

_(İrem — 4–5 questions from the M4 report, plus the M7 question. For each: the question in one sentence, the M4 query
against the core tables, the rules it repeats (filter · clock · coverage · calendar · history), how often and by whom.)_

| # | Question | Asked how often, by whom | Rules the core query repeats |
|---|---|---|---|
Four questions come from the M4 report; Q5 is the M7 question. Every core query repeats the same rules: the quality
filter, the UTC → local clock (done in Python, because SQL cannot apply daylight saving time), and, for daily questions,
the coverage rule and the calendar.

| # | Question | Asked how often, by whom | Rules the core query repeats |
|---|---|---|---|
| Q1 | At what local hour does demand peak in each region, and how does that change by month? | Once per report (M4 §5, M8); would be a dashboard chart | filter · clock |
| Q2 | How much lower is demand on a holiday than on the same weekday in the same month? | Once per report (M4 §5) | filter · clock · coverage · calendar |
| Q3 | How does hourly demand depend on the temperature of the region's city? | Once per report (M4 §6); again whenever a feature is designed for M7 | filter (demand and temperature) · clock · history (region → city) |
| Q4 | How accurate is EIA's day-ahead forecast in each region, and is it worse on hot days? | Every report (M4 §3, §7, M8); a monitoring number after each run | filter (D and DF) · clock · coverage · calendar (season) · history |
| Q5 (M7) | Can weather and calendar features predict next-day demand better than EIA's day-ahead forecast? | Every pipeline run that rebuilds the M7 training table | all five: filter · clock · coverage · calendar · history |

**Core queries** (against the M2/M3 tables; the local-time step that follows each one is Python):

```sql
-- Q1, Q2: trusted actual demand per region and UTC hour
SELECT r.respondent, d.period_utc, d.value_mwh
FROM demand_clean d
JOIN region r      ON r.region_key = d.region_key
JOIN series_type s ON s.type_key   = d.type_key
WHERE s.type_code = 'D' AND d.value_mwh IS NOT NULL;
-- then in Python: tz_convert per region → local hour, local date, month;
-- Q2 also: keep days with ≥ 20 hours, mark US holidays, compare with the same weekday in the same month
```

```sql
-- Q3: demand and the temperature of the region's city, same UTC hour
SELECT r.respondent, d.period_utc, d.value_mwh, w.temperature_c
FROM demand_clean d
JOIN region r               ON r.region_key   = d.region_key
JOIN series_type s          ON s.type_key     = d.type_key
JOIN map_region_location m  ON m.region_key   = d.region_key
JOIN weather_clean w        ON w.location_key = m.location_key AND w.observed_at = d.period_utc
WHERE s.type_code = 'D' AND d.value_mwh IS NOT NULL AND w.temperature_c IS NOT NULL;
-- then in Python: local hour (the relationship is much stronger at a fixed hour, M4 F-09)
```

```sql
-- Q4: actual and forecast in the same hour, both trusted
SELECT r.respondent, a.period_utc, a.value_mwh AS actual, f.value_mwh AS forecast
FROM demand_clean a
JOIN demand_clean f       ON f.region_key = a.region_key AND f.period_utc = a.period_utc
JOIN map_series_type ma   ON ma.type_key = a.type_key AND ma.role = 'actual'
JOIN map_series_type mf   ON mf.type_key = f.type_key AND mf.role = 'forecast'
JOIN region r             ON r.region_key = a.region_key
WHERE a.value_mwh IS NOT NULL AND f.value_mwh IS NOT NULL;
-- then in Python: APE per hour, local date, days with ≥ 20 paired hours, daily MAPE,
-- join the Q3 temperature, hottest 10% of summer days per region
```

Q5 needs everything Q3 and Q4 need, per region and local day, every time the training table is rebuilt. Three of the five
questions repeat all of the filter, clock and coverage rules, and three group by calendar attributes the core tables do not
carry (holiday, working day, season): this is why the rules moved into `build_serving.py` and why the serving layer has a
`dim_date` (§2).
## 2. The design

```mermaid
erDiagram
    dim_region ||--o{ fact_region_hour : region_key
    dim_region ||--o{ fact_region_day  : region_key
    dim_date   ||--o{ fact_region_hour : date_key
    dim_date   ||--o{ fact_region_day  : date_key
    dim_region { int region_key PK
                 text respondent
                 text time_zone
                 text city }
    dim_date   { int date_key PK
                 text local_date
                 int is_holiday
                 int is_working_day
                 text season }
    fact_region_hour { int region_key FK
                       text period_utc
                       int date_key FK
                       int local_hour
                       real demand_mwh
                       real forecast_mwh
                       real abs_pct_error
                       real temperature_c }
    fact_region_day  { int region_key FK
                       int date_key FK
                       int pair_hours
                       real ape_sum
                       real demand_sum_mwh
                       real temp_sum_c
                       int is_valid_day }
```

| Table | Grain (one sentence) | Built from | Rebuilt |
|---|---|---|---|
| `fact_region_hour` | One row per region per UTC hour in which EIA reported demand (D) or its forecast (DF). | `demand_clean`, `weather_clean`, `map_series_type`, `map_region_location` | every run, one transaction |
| `fact_region_day` | One row per region per local calendar day. | `fact_region_hour` (same transaction) | every run, one transaction |
| `dim_date` | One row per local calendar day, from the first to the last local date in the facts. | the facts' date range + US federal holiday rules | every run, one transaction |
| `dim_region` | One row per region (balancing authority). | `region`, `location`, `map_region_location` | every run, one transaction |

| Column | Table | Additive / semi-additive / non-additive | Stored with |
|---|---|---|---|
| `demand_mwh`, `forecast_mwh` | hour | additive (energy in the hour) | — |
| `abs_pct_error` | hour | non-additive (a ratio) | rolled up as `ape_sum` / `pair_hours` |
| `temperature_c`, `humidity_pct` | hour | non-additive (a level) | rolled up as `temp_sum_c` / `temp_hours` |
| `precip_mm` | hour | additive | — |
| `hours_present`, `demand_hours`, `pair_hours`, `temp_hours` | day | additive (counts) | — |
| `demand_sum_mwh`, `ape_sum`, `error_sum_mwh`, `temp_sum_c` | day | additive (sums) | the matching count: MAPE = `ape_sum / pair_hours`, bias = `error_sum_mwh / pair_hours`, mean temperature = `temp_sum_c / temp_hours` |
| `demand_max_mwh`, `temp_max_c` | day | non-additive (extremes) | rolls up with `MAX`, never `SUM` or `AVG` |
| `expected_hours` | day | additive per region | 23 / 24 / 25 on DST days |
| `is_valid_day` | day | flag | `SUM(is_valid_day)` counts valid days |

**Rules applied in the build (once):**

- **Quality filter:** a value is trusted when its cleaned value is not NULL (flags `ok`, `unusual_high`, `unusual_low`,
  `forecast_mismatch`; the M4 choice). The flags are kept next to the values, so a stricter filter (`ok` only) is a
  `WHERE` on the hourly table.
- **Clock:** every UTC hour is converted in Python with the region's IANA time zone (`zoneinfo`, DST included) to a
  local date and local hour; never `'+N hours'` in SQL.
- **Coverage:** `is_valid_day = pair_hours >= 20` is a column; failing days stay in the table and can be counted.
- **Calendar:** `dim_date` carries US federal holidays (observed dates, `pandas` `USFederalHolidayCalendar`), weekends,
  working days and meteorological seasons. State holidays are not included.
- **Entity history:** `dim_region` attributes are type 1 (§3).
- **Weather to region:** each region's representative city (`map_region_location`), joined on the same UTC hour.

### Star or not

A star, because the questions slice the same facts by the calendar (local hour, month, season, holiday) and by region,
and two fact tables at different grains (hour and day) must give comparable answers: they share `dim_region` and
`dim_date` (conformed). The two grains are separate tables, never mixed: `fact_region_hour` answers the hourly profile
and temperature questions, `fact_region_day` the error, coverage and hot-day questions. `dim_region` has only three rows,
but it is where the time zone and the representative city live, the two things every question needs and the core
tables do not carry.

## 3. History

| Entity | Attribute | Type 1 / 2 | Why |
|---|---|---|---|
| region | `respondent` (EIA code) | — | the natural key; a change would be a new entity |
| region | `respondent_name` | 1 | a spelling or naming change should not change last month's analysis |
| region | `time_zone` | 1 | fixed by geography; set in code |
| region | `city`, `location_key` | 1 | our mapping decision (M3); if we changed the city, we would rebuild all history with the new one |
| location | `latitude`, `longitude` | 1 | the Open-Meteo grid cell; see evidence |

### Evidence of change

#### EIA (region names and codes)


The raw files are JSON, so the check reads them in Python (no database involved): `src/eia_history.py` collects every
distinct `respondent-name` that EIA returned for each respondent, over all retrievals, plus the type names and units.

```python
for p in files:
    ts = p.stem.split("_", 1)[0]
    for rec in json.loads(p.read_text(encoding="utf-8"))["response"]["data"]:
        names[rec.get("respondent")][rec.get("respondent-name")].add(ts)
        types[rec.get("type")].add(rec.get("type-name"))
        units.add(rec.get("value-units"))
```

```
147 raw files, 22 retrieval times, 20261010T154440Z .. 20261129T101004Z
CISO: 'California Independent System Operator' in 22 retrievals (20261010T154440Z .. 20261129T101004Z)
ERCO: 'Electric Reliability Council of Texas, Inc.' in 22 retrievals (20261010T154440Z .. 20261129T101004Z)
NYIS: 'New York Independent System Operator' in 22 retrievals (20261010T154440Z .. 20261129T101004Z)
type names: {'D': ['Demand'], 'DF': ['Day-ahead demand forecast']}
value-units: ['megawatthours']
```

**Result:** one name per respondent in every retrieval (22 retrieval times, 10 Oct – 29 Nov 2026, Tuba's laptop);
the type names and the unit have not changed either. `respondent_name` stays **type 1**: the loader already keeps the
newest retrieval's name (`UPSERT_REGION`), and a renaming would not change any number we report.
_(Re-run on the scheduled machine before tagging and replace the output above: it holds more retrievals.)_

#### Open-Meteo (locations)

The raw files are JSON, so the check reads them in Python (no database involved): every distinct
(latitude, longitude, elevation, UTC offset) that Open-Meteo returned for each location, over all retrievals.

```python
import json, pathlib, collections
seen = collections.defaultdict(set)
files = sorted(pathlib.Path("data/raw/open_meteo").glob("*.json"))
for p in files:
    ts, code = p.stem.split("_", 1)
    b = json.loads(p.read_text(encoding="utf-8"))
    seen[code].add((b.get("latitude"), b.get("longitude"), b.get("elevation"), b.get("utc_offset_seconds")))
print(f"{len(files)} raw files, {files[0].stem[:16]} .. {files[-1].stem[:16]}")
for code in sorted(seen):
    print(code, "distinct (lat, lon, elevation, utc_offset):", sorted(seen[code]))
```

```
12 raw files, 20261008T093927Z .. 20261127T181404Z
CISO distinct (lat, lon, elevation, utc_offset): [(34.059753, -118.2375, 87.0, 0)]
ERCO distinct (lat, lon, elevation, utc_offset): [(29.771528, -95.33099, 20.0, 0)]
NYIS distinct (lat, lon, elevation, utc_offset): [(40.738136, -74.04254, 27.0, 0)]
```

**Result:** one distinct value per location: nothing has changed across the retrievals on this machine (4 retrieval
times, 8 Oct – 27 Nov 2026). The returned coordinates differ from the requested ones (grid snapping, M1), but they are
stable, so `latitude`, `longitude` and `elevation` stay **type 1**. _(Re-run on the scheduled machine before tagging and
replace the output above: it holds more retrievals.)_

### Changes of identity
**Locations (İrem):** none. The three locations (NYIS → New York, ERCO → Houston, CISO → Los Angeles) have kept their code, their region and their returned grid cell in every retrieval, and the requested coordinates in `OPENMETEO_LOCATIONS` have not changed since M1. If we ever chose a different city for a region, it would be a **new entity**, not a new version: its temperatures are a different series, so comparing before with after would mislead. We would add a new `location` row and a new row in `data/mappings/region_location.csv`, and rebuild the serving layer from the new mapping; the break would be marked by the mapping's `decided_at` date.

**Regions (Tuba):** none. The three respondent codes (NYIS, ERCO, CISO) and their names have been the same in every retrieval since M1, and the codes in `EIA_RESPONDENTS` have not changed. A new `respondent_name` for the same code would be a type 1 overwrite (same grid, new label). A changed or retired code is different: EIA returns no rows for a retired code without an error (only freshness would show it, `pipeline.md` §5), and a merged or split balancing authority covers a different area, so its demand is a different series. It would be a **new entity**: a new `region` row, a new row in `region_location.csv` with its own `decided_at`, a time zone in `REGION_TZ`, and a rebuild of the serving layer. The old code's history stays under the old key and is never joined to the new one.

## 4. Physical design

_(Tuba — everything in this section comes from `python src/measure.py`.)_

### Size and growth

### Questions and plans

| Question | Plan | Time (ms) |
|---|---|---|

### Indexes

| Index | For query | Plan before → after | Time before → after | Build time and size, without → with |
|---|---|---|---|---|

### The storage choice

### Views or tables

### measure.py output

## 5. Validation

The serving checks run in `validate.py`, right after `build_serving.py` (same run, same exit code). Each STOP check was
shown to fail by a drill switch in `build_serving.py`, off by default: `SERVING_DRILL=<name>` builds a wrong serving
layer on purpose (`$env:SERVING_DRILL = "between_join"`, then `python src/run_pipeline.py --skip-ingest`, then
`Remove-Item Env:SERVING_DRILL`). Drills run on Esma's laptop on 2026-12-11, 20:31–20:54 UTC; a normal run afterwards
rebuilt the correct layer.

| Check | Level | What it caught when we broke the build on purpose | Runner exit code |
|---|---|---|---|
| Every cleaned D and DF row accounted for (`SUM(has_actual)` = D rows in `demand_clean`, same for DF) | STOP | `drop_flagged` (the quality filter as a `WHERE`, flagged hours dropped): `D 206,188 = 208,928; DF 205,814 = 208,550` | 1 (validate.py) |
| Each region-hour exactly once (no duplicate `(region_key, period_utc)`; day table holds every hour once) | STOP | `between_join` (weather matched to the hour and the next hour, as a `BETWEEN` would): `208869 duplicated region-hours`; the count check also failed (`D 417,793 = 208,928`) | 1 |
| No fact without its date and region (every `date_key` in `dim_date`, every `region_key` in `dim_region`) | STOP | `short_calendar` (calendar ends one day early): `44 hourly and 3 daily rows without a dim_date / dim_region row`. Every row count passed in this drill: only this check saw the error. | 1 |
| Additive parts agree with the core (CISO: `SUM(ape_sum) / SUM(pair_hours)` from `fact_region_day` vs the MAPE computed from `demand_clean`) | STOP | `ok_only_day` (a stricter filter in the daily table only): `5.245308 vs core 5.220084`. Also failed in `drop_flagged` (`5.250541`) and `between_join` (`5.219544`). | 1 |
| At most 2% of region-days fail coverage (`is_valid_day = 0`) | WARN | In `drop_flagged`: `329 of 8,709 region-days not valid (3.78%)`; normally 33 (0.38%). | — (WARN does not fail the run) |

Why more than a row count: in `short_calendar` every count was right and only the dimension check failed; in
`between_join` the count doubled, but only the duplicate check names the cause.

There is no type 2 dimension, so the "one current version per entity" check does not apply (§3).

## 6. What this design doesn't handle

- **Questions at the weather grid point, not the region.** Temperature is one city per region (§3); a question about
  inland Texas or California heat cannot be answered without new locations, and `fact_region_hour` would then need a
  location dimension (one more grain, a separate fact table).
- **Local-hour questions across regions at the same instant.** `local_hour` and `date_key` are each region's own clock;
  comparing regions "at 17:00" compares different UTC hours. A UTC-instant question uses `period_utc` instead.
- **State holidays and events.** `dim_date` knows US federal holidays only; a Texas or California holiday, or a storm
  such as Uri, is not in the calendar and would be a new column.
- **A stricter quality filter at the daily grain.** The daily sums use the M4 filter; an `ok`-only MAPE by day needs the
  hourly table (`WHERE demand_flag = 'ok' AND forecast_flag = 'ok'`), which is slower.
- **Weather forecasts.** The facts hold observed weather; M7's fair comparison with EIA needs forecasts made a day
  ahead, which the serving layer does not have (M4 §8).
- **Full rebuild every run.** About 209,000 hourly rows rebuild in seconds today; if the data grew 100×, we would first
  rebuild only the days the latest load touched, with a check that the result equals a full rebuild.
