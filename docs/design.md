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
| Q1 | | | |
| Q2 | | | |
| Q3 | | | |
| Q4 | | | |
| Q5 | | | |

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

_(Tuba — query over the raw EIA files: has `respondent-name` (or any region attribute) ever changed between retrievals?
Paste the query and its result.)_

#### Open-Meteo (locations)

_(İrem — query over the raw Open-Meteo files: have the returned latitude, longitude or elevation ever changed between
retrievals? Paste the query and its result.)_

### Changes of identity

_(Tuba / İrem — any region or location that moved, merged or was replaced; if none, say so.)_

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
