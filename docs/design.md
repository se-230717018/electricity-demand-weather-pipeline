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

All numbers below come from `python src/measure.py`, run on Tuba's laptop (MacBook Air, SQLite 3.45.3, Python 3.12.7)
on 2026-12-13 against the database as of 29 Nov 2026. The script copies `data/grid.db` to a temporary file and measures
there: index builds and rebuilds never touch the real database (hashed before and after). Times are the median of 5 runs
after one warm-up run.

### Size and growth

| Table | Rows | Size (with its indexes) | Bytes per row | New rows per day | Growth per year |
|---|---|---|---|---|---|
| `fact_region_hour` | 208,038 | 14.7 MB | 71 | 72 (3 regions × 24 h) | 1.9 MB |
| `fact_region_day` | 8,673 | 0.5 MB | 61 | 3 | 0.1 MB |
| `dim_date` | 2,891 | 0.2 MB | 71 | 1 | < 0.1 MB |
| `dim_region` | 3 | 0.0 MB (one page) | — | 0 | 0 |
| **serving layer** | | **15.5 MB** | | | **≈ 2.0 MB** |
| core tables (`demand`, `demand_clean`, `weather`, `weather_clean`) | | 119.8 MB | | | ≈ 15 MB |

The serving layer is 13 % of the core tables, because it keeps one row per region-hour (D and DF side by side) instead
of one per series, and no `_raw` columns. A full rebuild (`build_serving.build`) takes **1.7 s** (median of 3; min and
max 1.7 s), less than 0.1 % of the hourly schedule. Growth is about 2 MB per year; even 100× the data (≈ 1.5 GB, more
regions or sub-hourly data) would rebuild in roughly 3 minutes if time grows linearly, still inside the hour. That is an
estimate, not a measurement.

### Questions and plans

| Question | Plan (`EXPLAIN QUERY PLAN`) | Time (ms) |
|---|---|---|
| Q1 peak local hour by month | `SCAN` hourly fact · dimensions by `INTEGER PRIMARY KEY` · temp B-tree for `GROUP BY` | 91.9 |
| Q2 holiday vs same weekday | `SCAN` daily fact · `dim_date` by primary key · automatic covering indexes and Bloom filters for the self-join | 5.1 |
| Q3 demand by temperature at 17:00 local | `SCAN` hourly fact · `dim_region` by primary key · temp B-tree for `GROUP BY` | 8.9 |
| Q4 MAPE on hot summer days vs others | `SCAN` daily fact · `dim_date` by primary key · temp B-tree for the window `ORDER BY` and the `GROUP BY` | 2.6 |
| Q5 M7 training table (8,640 rows) | `SCAN` daily fact · both dimensions by primary key · temp B-tree for `ORDER BY` | 10.2 |

Every question reads its whole fact table (`SCAN`): each one aggregates the full history, so no index can avoid reading
every row. The dimension lookups are already the fastest path SQLite has: `date_key` and `region_key` are
`INTEGER PRIMARY KEY`, so each lookup is a rowid search. The slowest question takes 92 ms.

### Indexes

Q1–Q5 scan everything, so the indexes were tested on the queries that read a *slice*: two point queries we expect once
there is a dashboard or a monitoring view (P1, P2), and the duplicate check that `validate.py` runs every hour (V1).

| Index | For query | Plan before → after | Time before → after | Build time and size, without → with |
|---|---|---|---|---|
| `idx_hour_region_period` on `fact_region_hour (region_key, period_utc)` | P1: one region, last 7 days, hourly (169 rows) | `SCAN` + temp B-tree for `ORDER BY` → `SEARCH USING INDEX (region_key=? AND period_utc>?)` | 6.30 → 0.09 ms | +59 ms per rebuild (1.70 → 1.76 s); +5.8 MB (+40 % of the table) |
| same index | V1: `validate.py`, each region-hour once | `SCAN` + temp B-tree for `GROUP BY` → `SCAN USING COVERING INDEX` | 82.1 → 46.2 ms | (same index) |
| `idx_day_region_date` on `fact_region_day (region_key, date_key)` | P2: one region, daily MAPE, last 90 days (90 rows) | `SCAN` + temp B-tree for `ORDER BY` → `SEARCH USING INDEX (region_key=? AND date_key>?)` | 0.21 → 0.03 ms | +2 ms; +0.1 MB |

With both indexes in place, Q1, Q3, Q4 and Q5 were unchanged (99.7, 8.9, 2.6, 10.4 ms), but **Q2 went from 5.1 to
402.5 ms**. Q2 reads only `fact_region_day` and the dimensions, so `idx_day_region_date` is the only index that could
change it: the planner used it for the self-join instead of the automatic index and Bloom filter it built before.

**Decision: no extra indexes for now.** `idx_day_region_date` saves 0.2 ms on a 9,000-row table and costs Q2 a factor
of 80. `idx_hour_region_period` makes P1 70× faster and V1 36 ms faster, but nobody runs P1 yet, and the index costs
59 ms on every hourly rebuild, more than the 36 ms it saves in `validate.py`, plus 5.8 MB. We will add it to
`build_serving.py` (non-unique, so the `between_join` drill in §5 still fails in `validate.py` and not at insert)
when a dashboard starts asking P1-type queries.

### The storage choice

The serving layer stays in the same **SQLite** file as the core tables. The whole database is 135 MB and grows by about
17 MB a year. There is one writer (the scheduled run), one reader at a time, and no server to keep alive on a laptop.
The rebuild needs a transaction around four tables: if any step fails, the previous serving layer stays in place
(`build_serving.py`), and SQLite gives us that inside one file. Most of the questions are aggregates over many rows, so a
columnar engine (DuckDB, Parquet) would scan faster, but every question already answers in under 0.1 s, and a second
engine would add a second copy of the data and a second dependency to keep in sync. We would reconsider if the hourly
fact table reached tens of millions of rows and Q1-type scans took seconds.

### Views or tables

**Tables.** The local clock is the rule every question needs, and it cannot be a SQL view: SQLite has no time zone
rules, so the UTC → local conversion with daylight saving time is done in Python (`zoneinfo`). A view could only give
UTC hours, or a fixed offset that is wrong for part of every year. Measured on the same question (daily MAPE per region,
valid days only, 8,640 region-days):

| Path | Time |
|---|---|
| Core tables + Python clock and coverage rule (what every query would have to repeat without the table) | 1,015 ms |
| `fact_region_day` | 3.1 ms |

The table answers 332× faster and costs one 1.7 s rebuild per hourly run. Because it is rebuilt from the cleaned tables
every run, it cannot drift from them, and `validate.py` checks that it doesn't (§5).

### measure.py output

```
measure.py · 2026-12-13T17:04Z · SQLite 3.45.3 · Python 3.12.7 · darwin

== 1. Size and growth ==
database file (copy, after VACUUM): 135.3 MB
table                     rows        size  bytes/row  rows/day  growth/year
demand                 415,679     49.0 MB        118       144       6.2 MB
demand_clean           415,679     28.1 MB         68       144       3.6 MB
weather                208,008     24.1 MB        116        72       3.0 MB
weather_clean          208,008     18.5 MB         89        72       2.3 MB
fact_region_hour       208,038     14.7 MB         71        72       1.9 MB
fact_region_day          8,673      0.5 MB         61         3       0.1 MB
dim_date                 2,891      0.2 MB         71         1       0.0 MB
dim_region                   3      0.0 MB       2731         0       0.0 MB
serving layer 15.5 MB = 13% of the core tables (119.8 MB); grows about 2.0 MB per year
dates covered: 2018-12-31 .. 2026-11-29
full rebuild (build_serving.build, 3 runs): median 1.7 s (min 1.7, max 1.7)

== 2. Questions and plans (serving layer, no extra indexes) ==
Q1 peak local hour by month: 91.9 ms, 864 rows
    plan: SCAN h | SEARCH r USING INTEGER PRIMARY KEY (rowid=?) | SEARCH d USING INTEGER PRIMARY KEY (rowid=?) | USE TEMP B-TREE FOR GROUP BY
Q2 holiday vs same weekday: 5.1 ms, 3 rows
    plan: CO-ROUTINE normal | SCAN f | SEARCH d USING INTEGER PRIMARY KEY (rowid=?) | USE TEMP B-TREE FOR GROUP BY | SCAN r USING COVERING INDEX sqlite_autoindex_dim_region_1 | BLOOM FILTER ON f (region_key=?) | SEARCH f USING AUTOMATIC PARTIAL COVERING INDEX (region_key=?) | SEARCH d USING INTEGER PRIMARY KEY (rowid=?) | BLOOM FILTER ON n (region_key=? AND year=? AND month=? AND weekday=?) | SEARCH n USING AUTOMATIC COVERING INDEX (region_key=? AND year=? AND month=? AND weekday=?)
Q3 demand by temperature, 17:00 local: 8.9 ms, 28 rows
    plan: SCAN h | SEARCH r USING INTEGER PRIMARY KEY (rowid=?) | USE TEMP B-TREE FOR GROUP BY
Q4 MAPE, hot summer days vs other: 2.6 ms, 3 rows
    plan: CO-ROUTINE summer | CO-ROUTINE (subquery-3) | SCAN f | SEARCH d USING INTEGER PRIMARY KEY (rowid=?) | USE TEMP B-TREE FOR ORDER BY | SCAN (subquery-3) | SCAN s | SEARCH r USING INTEGER PRIMARY KEY (rowid=?) | USE TEMP B-TREE FOR GROUP BY
Q5 M7 training table: 10.2 ms, 8,640 rows
    plan: SCAN f | SEARCH r USING INTEGER PRIMARY KEY (rowid=?) | SEARCH d USING INTEGER PRIMARY KEY (rowid=?) | USE TEMP B-TREE FOR ORDER BY

== 3. Indexes (each measured without, then with) ==
parameters: region_key 1, since 2026-11-22T09:00Z (P1), since 20260901 (P2)
P1 one region, last 7 days, hourly (dashboard)  [idx_hour_region_period]  (169 rows)
    plan before: SCAN fact_region_hour | USE TEMP B-TREE FOR ORDER BY
    plan after:  SEARCH fact_region_hour USING INDEX idx_hour_region_period (region_key=? AND period_utc>?)
    time: 6.30 ms -> 0.09 ms
    index build: 59 ms, +5.8 MB (serving rebuild 1.7 s -> 1.7 s)
V1 validate.py: each region-hour once  [idx_hour_region_period]  (1 rows)
    plan before: CO-ROUTINE (subquery-1) | SCAN fact_region_hour | USE TEMP B-TREE FOR GROUP BY | SCAN (subquery-1)
    plan after:  CO-ROUTINE (subquery-1) | SCAN fact_region_hour USING COVERING INDEX idx_hour_region_period | SCAN (subquery-1)
    time: 82.13 ms -> 46.16 ms
    index build: 59 ms, +5.8 MB (serving rebuild 1.7 s -> 1.7 s)
P2 one region, daily MAPE, last 90 days (monitoring)  [idx_day_region_date]  (90 rows)
    plan before: SCAN fact_region_day | USE TEMP B-TREE FOR ORDER BY
    plan after:  SEARCH fact_region_day USING INDEX idx_day_region_date (region_key=? AND date_key>?)
    time: 0.21 ms -> 0.03 ms
    index build: 2 ms, +0.1 MB (serving rebuild 1.7 s -> 1.7 s)
questions Q1-Q5 with both indexes (a full scan must not get slower):
    Q1 peak local hour by month: 99.7 ms
    Q2 holiday vs same weekday: 402.5 ms
    Q3 demand by temperature, 17:00 local: 8.9 ms
    Q4 MAPE, hot summer days vs other: 2.6 ms
    Q5 M7 training table: 10.4 ms

== 4. Views or tables: daily MAPE per region (Q4's first step), valid days only ==
core tables + Python clock (what a view would have to do each time): 1,015 ms, 8,640 days
serving table fact_region_day:                                    3.1 ms, 8,640 days
the table answers 332x faster; it costs one rebuild of 1.7 s per hourly run

data/grid.db unchanged: OK (hashed before and after)
```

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
