# Electricity Demand & Weather Pipeline

A data pipeline that collects hourly electricity demand for three U.S. grid regions together with
hourly weather data, as the foundation for testing whether weather improves day-ahead demand forecasts.

## The question

Can weather data improve day-ahead electricity demand forecasts? We will predict next-day hourly
demand for three U.S. balancing authorities (New York, Texas, California) from temperature, humidity,
time-of-day and calendar features, and compare our forecasts against the day-ahead forecasts EIA
already publishes (series DF), which gives us a real-world benchmark. We will also explain how strongly
demand depends on temperature in each region, and whether the relationship is driven by cooling,
heating, or both.

## Data sources

Full provenance, licences and known issues are in **[docs/sources.md](docs/sources.md)**.

- **EIA Hourly Electric Grid Monitor** — hourly demand (D) and day-ahead forecast (DF) for NYIS, ERCO and CISO. *Source: U.S. Energy Information Administration.*
- **Open-Meteo Historical Weather API** — hourly temperature, humidity and precipitation for one representative city per region. *[Weather data by Open-Meteo.com](https://open-meteo.com/), licensed under CC BY 4.0.*

## How to run it

Requirements: Python 3.10+ and Git.

**1. Clone the repository**
```bash
git clone https://github.com/se-230717018/electricity-demand-weather-pipeline.git
cd electricity-demand-weather-pipeline
```

**2. Create and activate a virtual environment**
```bash
python -m venv .venv
# Windows (PowerShell):
.venv\Scripts\Activate.ps1
# macOS / Linux:
source .venv/bin/activate
```

**3. Install the requirements**
```bash
pip install -r requirements.txt
```

**4. Configure environment variables**

Copy the template and fill in your own EIA API key (free: https://www.eia.gov/opendata/register.php):
```bash
# Windows (PowerShell):
Copy-Item .env.example .env
# macOS / Linux:
cp .env.example .env
```

| Variable | Meaning |
|---|---|
| `EIA_API_KEY` | Your personal EIA API key (never commit it) |
| `START_DATE`, `END_DATE` | Date range for both sources, UTC, `YYYY-MM-DD` |
| `EIA_RESPONDENTS` | Comma-separated balancing authorities, e.g. `NYIS,ERCO,CISO` |
| `OPENMETEO_LOCATIONS` | One city per region as `CODE:LAT:LON`, comma-separated |
| `OPENMETEO_HOURLY` | Weather variables to request |

`.env` is listed in `.gitignore` and is never committed.

**5. Run the ingestion**

From the repository root:
```bash
python src/ingest.py
```

A full run makes about 85 requests and takes a few minutes. It ends with a summary showing, for each
source, how many files and records were retrieved and whether anything failed. Every run writes new
files named with a UTC timestamp, so earlier raw files are never overwritten.

## Repository structure

```
.
├── README.md            ← this file
├── .gitignore           ← keeps .env, raw data, the database and local environments out of Git
├── .env.example         ← template of required environment variables (no real values)
├── requirements.txt     ← Python dependencies
├── data/
│   ├── raw/             ← landed data, exactly as received (not committed, see below)
│   │   ├── eia/           <UTC timestamp>_<REGION>_pageNNN.json
│   │   └── open_meteo/    <UTC timestamp>_<REGION>.json
│   └── grid.db          ← SQLite database built by src/load.py (not committed)
├── sql/
│   ├── schema.sql       ← every table, STRICT, safe to run more than once
│   └── queries/
│       ├── demand_by_temperature.sql        ← analytical query (M2, raw tables)
│       └── demand_by_temperature_clean.sql  ← same query on the cleaned layer (M3)
├── src/
│   ├── ingest.py        ← M1: API → data/raw/ (retries, timeouts, pagination, run summary)
│   ├── db.py            ← connect() (foreign keys ON) and shared conversion helpers
│   ├── load.py          ← M2: data/raw/ → data/grid.db in one transaction, with run summary
│   ├── load_eia.py      ← EIA files → region, series_type, demand
│   ├── load_weather.py  ← Open-Meteo files → location, weather (and quarantine)
│   ├── checks.py        ← six PASS/FAIL checks on a temporary copy of the database
│   ├── key_tests_eia.py      ← key tests on raw EIA files
│   └── key_tests_weather.py  ← key tests on raw Open-Meteo files
├── tests/
│   └── test_clean_demand.py  ← unit tests: one per demand flag rule, on an in-memory database
└── docs/
    └── sources.md       ← data source cards
```

**Why raw data is not in the repository:** `data/raw/` is git-ignored. Raw files grow with every run,
and EIA data can only be retrieved with a personal API key. Anyone with their own key can regenerate the
data by following the steps above.
## Data Quality (M3)

Profiling found the main problems in demand rather than weather: 336 day-ahead forecast hours that never
arrived and 184 whole-day zero forecasts in NYIS (all missing forecast hours fall in 2024–2026), zero or
near-zero actual demand in NYIS and CISO, 22 unreported CISO hours, and actual-demand gaps on the nights
clocks go back. Weather has no missing or impossible values; its extreme temperatures are real events and are
flagged, not removed. The cleaned layer keeps every raw row with its raw value, a cleaned value (NULL where it
is not trusted, never imputed) and a flag explaining the difference. Full findings, decisions and limitations:
**[docs/cleaning_report.md](docs/cleaning_report.md)** · profile: [notebooks/m3_profile.ipynb](notebooks/m3_profile.ipynb).

### How to build and check everything

From a fresh clone with landed raw data in `data/raw/` (steps 1–5 of *How to run it*):

```bash
python src/load.py               # raw files -> M2 tables (data/grid.db)
python src/clean.py              # M2 tables -> cleaned layer (demand_clean, weather_clean, mapping tables)
python src/validate.py           # data-quality checks: PASS / WARN / STOP (exit 1 on any STOP)
python src/validate_selftest.py  # optional: makes every STOP check fail once on a temporary copy
python -m unittest discover tests -v  # unit tests for the demand flag rules (no data or grid.db needed)
```

`clean.py` only reads the M2 tables; it hashes them before and after and rolls back if anything changed.
Thresholds live in `src/clean_config.py`; name, category and identity decisions live in `data/mappings/*.csv`.

## Exploration (M4)

![Demand vs temperature](figures/fig4_temperature_vs_demand.png)

EIA's own day-ahead forecast misses hourly demand by 2.66 % (NYIS), 2.43 % (ERCO) and 5.13 % (CISO) on
average (MAPE, cleaned hours); this is the number our M7 model has to beat. Demand is U-shaped in temperature
in NYIS and ERCO (heating and cooling) and rises only with heat in CISO, so a single linear temperature term
would hide the effect. On the hottest summer days EIA's forecast gets worse in NYIS but better in ERCO.
Full analysis, findings and limits: **[docs/eda_report.md](docs/eda_report.md)** · notebook:
[notebooks/m4_eda.ipynb](notebooks/m4_eda.ipynb) · figures: [figures/](figures/).

The notebook only reads the database (read-only connection) and checks at the end that every table is unchanged.
After building the database (*How to build and check everything* above):

```bash
jupyter nbconvert --to notebook --execute --inplace notebooks/m4_eda.ipynb
```

## Pipeline (M5)

One command runs every step (ingest → load → clean → validate) and stops at the first failure:

```bash
python src/run_pipeline.py                 # fetch, load, clean, validate
python src/run_pipeline.py --skip-ingest   # rebuild from landed raw data, no API calls
python src/monitor.py                      # is it healthy?
```

**Schedule:** hourly at minute 26 with Windows Task Scheduler; the exported task is
[`ops/task_scheduler.xml`](ops/task_scheduler.xml), which calls [`ops/run_pipeline.bat`](ops/run_pipeline.bat).
`monitor.py` has its own hourly task ([`ops/run_monitor.bat`](ops/run_monitor.bat)).

**When it fails:** the runner stops at the failing step, does not run the later ones, and exits with that step's code
(124 for a timeout, 75 if another run is still going); every step is recorded in `data/pipeline_log.db`. A missed or
failed run loses nothing: the next run starts from the last landed hour minus an overlap and fills the gap, and
`monitor.py` raises an ALARM for the gap, missing hours and stale data. Design, operations and evidence:
**[docs/pipeline.md](docs/pipeline.md)**.

## Serving layer (M6)

`src/build_serving.py` runs in the pipeline after `clean.py` and rebuilds, in one transaction, a small star schema that
applies the M4 rules once (trusted values, each region's local clock with DST, the 20-hour coverage rule, US holidays):

| Table | Grain |
|---|---|
| `fact_region_hour` | one row per region per UTC hour (demand, EIA forecast, error, the city's weather, local date and hour) |
| `fact_region_day` | one row per region per local day (sums with their counts, so MAPE and means re-aggregate; `is_valid_day`) |
| `dim_date` | one row per local day (holiday, working day, season) |
| `dim_region` | one row per region (time zone, representative city) |

`validate.py` stops the run if the serving layer disagrees with the cleaned tables (reconciliation, each region-hour once,
no fact without its dimension row, MAPE from the daily sums equals the core). `python src/measure.py` measures sizes,
plans and timings on a copy of the database. Design, history decisions, measurements and drills:
**[docs/design.md](docs/design.md)**.

## Model (M7)

We predict the mean hourly electricity demand of the next local day for each region (NYIS, ERCO, CISO), at 10:00 local time the
day before.

**Question:** can weather and calendar features forecast a region's next-day demand better than EIA's own day-ahead forecast?
**Answer: not with the data we store.** Final test set 2025-10-01 … 2026-12-22 (1,325 region-days), MAPE of the daily mean demand:

| Forecast | All regions | CISO | ERCO | NYIS |
|---|---|---|---|---|
| Our model (ridge, with guard) | 4.23 % | 3.49 % | 4.15 % | 5.07 % |
| Level (training mean per weekday × month) | 9.98 % | 6.57 % | 16.55 % | 6.83 % |
| Persistence (same weekday, a week earlier) | 6.82 % | 6.21 % | 6.73 % | 7.53 % |
| EIA day-ahead (published) | 4.14 % | 8.67 % | 1.37 % | 2.32 % |
| EIA, recent offset removed (best baseline) | 1.63 % | 2.18 % | 1.31 % | 1.40 % |

**Key line: our model 4.23 % against 1.63 % for the best baseline; difference +2.60 points, 95 % interval [+2.26, +2.95].** It beats both simple baselines in every
region, and EIA's published forecast only in CISO, where that forecast has drifted too low. The missing information is
tomorrow's weather: we store observed weather, not forecasts.

`run_pipeline.py` now also runs `src/build_training.py` (the training table), `src/validate_training.py` (STOP checks against
leakage) and, as the last step, `src/train_model.py`, which writes the model and its card with the id of the run that built
them. To rebuild:

```bash
python src/run_pipeline.py --skip-ingest   # rebuilds serving layer, training table, model and model card
cat models/ridge_day_ahead.json            # every number in docs/model_report.md, sections 4-11
```

Report: **[docs/model_report.md](docs/model_report.md)** · card: [models/ridge_day_ahead.json](models/ridge_day_ahead.json) ·
ceiling estimate: `python src/ceiling.py`.

## Status

M7 — model trained by the pipeline since 2026-12-23; evaluation in [docs/model_report.md](docs/model_report.md). Pipeline scheduled since 2026-11-28.

## Team

| Name | GitHub |
|---|---|
| Esma Gül Baş | [se-230717042](https://github.com/se-230717042) |
| İrem Çakmak | [se-230717018](https://github.com/se-230717018) |
| Tuba Arpaçay | [se-230717038](https://github.com/se-230717038) |

## Data Model (M2)

The raw files are loaded into a SQLite database, `data/grid.db`, defined in [`sql/schema.sql`](sql/schema.sql).
Every table is `STRICT`, every relationship is a declared foreign key, and every table keeps `retrieved_at` and
`source_file`: the landed file each row came from. Timestamps are stored as text in ISO 8601 UTC
(`2019-01-01T00:00Z`); a `CHECK` constraint rejects any other format in the event tables.

### ER diagram

```mermaid
erDiagram
    REGION ||--o{ DEMAND : "has hourly values"
    SERIES_TYPE ||--o{ DEMAND : "classifies"
    REGION ||--|{ LOCATION : "is represented by"
    LOCATION ||--o{ WEATHER : "records"

    REGION {
        INTEGER region_key PK
        TEXT respondent UK
        TEXT respondent_name
        TEXT retrieved_at
        TEXT source_file
    }
    SERIES_TYPE {
        INTEGER type_key PK
        TEXT type_code UK
        TEXT type_name
        TEXT retrieved_at
        TEXT source_file
    }
    LOCATION {
        INTEGER location_key PK
        TEXT location_code UK
        INTEGER region_key FK
        REAL latitude
        REAL longitude
        REAL elevation_m
        TEXT retrieved_at
        TEXT source_file
    }
    DEMAND {
        INTEGER region_key PK, FK
        INTEGER type_key PK, FK
        TEXT period_utc PK
        REAL value_mwh
        TEXT retrieved_at
        TEXT source_file
    }
    WEATHER {
        INTEGER location_key PK, FK
        TEXT observed_at PK
        REAL temperature_c
        REAL relative_humidity_pct
        REAL precipitation_mm
        TEXT retrieved_at
        TEXT source_file
    }
    QUARANTINE {
        INTEGER quarantine_id PK
        TEXT source
        TEXT source_file
        TEXT record_ref
        TEXT reason
        TEXT raw_record
        TEXT retrieved_at
    }
```

### Grain of every table

| Table | Kind | One row means… |
|---|---|---|
| `region` | entity | one EIA balancing authority (grid region), e.g. NYIS |
| `series_type` | entity | one EIA series type: `D` (actual demand) or `DF` (day-ahead demand forecast) |
| `location` | entity | one weather point that represents a region (New York for NYIS, Houston for ERCO, Los Angeles for CISO) |
| `demand` | event | one region's value for one series type in one UTC hour |
| `weather` | event | the weather at one location in one UTC hour |
| `quarantine` | quarantine | one raw record we could not load yet, with the reason, its source file and the raw record itself |

Entities have an integer surrogate key (`INTEGER PRIMARY KEY`) and keep the source's identifier as
`NOT NULL UNIQUE` (`respondent`, `type_code`, `location_code`). Event tables are keyed on what identifies one
event: `(region_key, type_key, period_utc)` and `(location_key, observed_at)`, all `NOT NULL`.

## How to build the database

From a fresh clone with landed raw data in `data/raw/` (steps 1–5 of *How to run it*):

```bash
python src/load.py      # builds data/grid.db from data/raw/ in one transaction
python src/load.py      # run it again: every table shows "+0" / "0 new" (idempotent)
python src/checks.py    # six checks on a temporary copy; expect "6/6 checks passed"
```

`load.py` never calls an API: it only reads `data/raw/`, so the database can be rebuilt at any time. Deleting
`data/grid.db` and running `load.py` again rebuilds it from scratch. The run summary ends with
`foreign_key_check: OK` and `STATUS: COMPLETE`; if any file cannot be read, the whole run is rolled back and it
prints `STATUS: FAILED`.

In the summary, `quarantined: N records this run` counts records that this run routed to quarantine; the number in
brackets is the size of the `quarantine` table. A record that is already quarantined is not added twice, so
re-running the load does not make the table grow.

To run the analytical query without the `sqlite3` command-line tool (e.g. on Windows):

```bash
python -c "import sqlite3; c=sqlite3.connect('data/grid.db'); q=open('sql/queries/demand_by_temperature.sql',encoding='utf-8').read(); cur=c.execute(q); print(*[d[0] for d in cur.description], sep=' | '); [print(*r, sep=' | ') for r in cur]"
```

## Decisions (M2)

### Unknown references

Every weather location must belong to a known grid region (`location.region_key` is a foreign key to `region`).
A location whose code (from the raw file name, e.g. `NYIS`) has no matching `region.respondent` is **not loaded and
not silently dropped**: it is written to the `quarantine` table with `reason = 'unknown region'`, the source file,
a short reference and the raw record. The same rule applies to weather rows that belong to such a location.
Quarantined records are counted in the load summary, so nothing disappears without a trace.

### Change over time

Every ingestion run re-downloads the full period, so the same (location, hour) can arrive in several raw files.
*(M5: ingestion is now incremental with an overlap, and the guard is strict, `>`; see [docs/pipeline.md](docs/pipeline.md).)*
We treat this as **type 1 change: the latest retrieval wins**. Rows are upserted with
`ON CONFLICT ... DO UPDATE ... WHERE excluded.retrieved_at >= weather.retrieved_at`, so a newer file overwrites
an older value and an older file never overwrites a newer one. The database keeps only the current value; the full
history remains in the timestamped raw files under `data/raw/`, which are never overwritten.

### Known issues — Open-Meteo

- **Parallel arrays:** the API returns `time`, `temperature_2m`, `relative_humidity_2m` and `precipitation` as
  separate arrays. The loader zips them by index into one row per hour.
- **Timestamp format:** Open-Meteo uses `YYYY-MM-DDTHH:MM`, EIA uses `YYYY-MM-DDTHH`. Both are normalised to
  `YYYY-MM-DDTHH:MMZ` (UTC) so that `weather.observed_at` and `demand.period_utc` can be joined directly.
- **Time zone:** all files are requested with `timezone=GMT`. The loader checks `utc_offset_seconds`; a file that is
  not in UTC is not loaded as-is.
- **Grid snapping:** the stored latitude/longitude are the ones Open-Meteo returned (centre of the model grid cell),
  not the ones we requested, e.g. NYIS requested 40.71, -74.01 → returned 40.738, -74.043.
- **One city per region:** each balancing authority is represented by a single city. Real grid regions span several
  climates (especially ERCO and CISO), so the weather is an approximation of the region's weather.
- **Model data:** values come from Open-Meteo's historical weather models, not from physical weather stations.
- **Missing values:** a `null` in Open-Meteo means the hour is not yet in the archive (end-of-period lag). It is
  stored as `NULL`, never as 0, and counted in the load summary.

### Key test findings — Open-Meteo (`src/key_tests_weather.py`)

Tested on one ingestion run (3 files, 203,760 hourly rows, 67,920 per location):

| Test | Result |
|---|---|
| Duplicate (location, time) within one run | 0 — the natural key holds |
| Files with `utc_offset_seconds` ≠ 0 | 0 — all files are UTC |
| Null values (temperature, humidity, precipitation) | 0 — END_DATE is set a few days back, so the archive lag did not affect our period |
| Location codes without an EIA region | none — NYIS, ERCO and CISO all match |

Across two runs the same 203,760 (location, hour) pairs appear twice, as expected; the latest-wins upsert keeps one.

### Keys

| Table | Key | Why it holds |
|---|---|---|
| `region` | surrogate `region_key`; natural key `respondent` (UNIQUE) | Key test: every respondent has exactly one `respondent-name` |
| `series_type` | surrogate `type_key`; natural key `type_code` (UNIQUE) | Key test: every type (`D`, `DF`) has exactly one `type-name` |
| `demand` | `(region_key, type_key, period_utc)` | Key test: 0 duplicate `(respondent, type, period)` in 407,180 raw records |
| `weather` | `(location_key, observed_at)` | See the Open-Meteo key test findings above |

Surrogate keys are integers assigned by SQLite, so joins stay short and do not depend on source codes. Entities and events are loaded with `INSERT ... ON CONFLICT DO UPDATE ... WHERE excluded.retrieved_at >= <table>.retrieved_at`: the newest file wins, and existing surrogate keys never change (no `INSERT OR REPLACE`). Loading the same files twice gives the same row counts.

### Missing values

- **EIA `value` empty or not a number** means *not reported*, not zero. It is stored as `NULL` and counted as `values_cleaned` in the run summary. In our run: **23 of 407,180** values (CISO demand 22, NYIS demand 1; none in the day-ahead forecast).
- **EIA record with a missing `respondent`, `type` or an unparseable `period`** cannot be keyed, so it goes to `quarantine` with a reason instead of being dropped silently. In our run: 0.
- **A file that cannot be read** (broken JSON, no `response.data`) stops the whole load and nothing is written (atomic load).
- Open-Meteo `null` values are described under *Known issues – Open-Meteo*.

### Key test findings – EIA (`src/key_tests_eia.py`)

One ingestion run (`20261010T154440Z`), 84 files:

| Test | Result |
|---|---|
| Records | 407,180 |
| Records with a missing key field | 0 |
| Duplicate `(respondent, type, period)` | 0 |
| Respondents with more than one name | 0 |
| Types with more than one name | 0 |
| Empty or non-numeric `value` | 23 (CISO `D` 22, NYIS `D` 1) |

## Analytical query

`sql/queries/demand_by_temperature.sql` answers: *how does electricity demand change with outdoor temperature in each region?*

Grain of the result: one row = one region × one 5 °C temperature band. Only actual demand (`D`) is used. Each demand hour is joined to its region's weather point at the same UTC hour; hours where demand or temperature is `NULL` are left out, and `hours` shows how many hours each average rests on.

Run it:

```bash
sqlite3 -header -column data/grid.db < sql/queries/demand_by_temperature.sql
```

Output (full load, 2026-10-10 run):

| respondent | band (°C) | hours | avg demand (MWh) | min | max |
|---|---|---:|---:|---:|---:|
| CISO | 0–5 | 451 | 23,000 | 16,725 | 29,071 |
| CISO | 5–10 | 5,573 | 22,695 | 13,519 | 31,226 |
| CISO | 10–15 | 17,082 | 22,939 | 91 | 30,636 |
| CISO | 15–20 | 21,593 | 24,531 | 14 | 43,002 |
| CISO | 20–25 | 12,872 | 27,069 | 12,224 | 45,116 |
| CISO | 25–30 | 6,862 | 29,143 | 12,193 | 50,378 |
| CISO | 30–35 | 2,980 | 31,905 | 11,819 | 51,104 |
| CISO | 35–40 | 435 | 35,483 | 21,829 | 50,609 |
| CISO | 40–45 | 47 | 39,686 | 31,492 | 46,643 |
| CISO | 45–50 | 1 | 40,700 | 40,700 | 40,700 |
| ERCO | -15 – -10 | 4 | 46,086 | 45,747 | 46,555 |
| ERCO | -10 – -5 | 67 | 62,405 | 43,776 | 78,155 |
| ERCO | -5–0 | 295 | 62,507 | 42,938 | 80,150 |
| ERCO | 0–5 | 1,518 | 53,233 | 36,083 | 76,612 |
| ERCO | 5–10 | 4,435 | 45,617 | 27,903 | 76,186 |
| ERCO | 10–15 | 6,989 | 41,668 | 27,670 | 62,440 |
| ERCO | 15–20 | 10,677 | 40,324 | 27,449 | 63,368 |
| ERCO | 20–25 | 17,986 | 44,652 | 29,221 | 78,210 |
| ERCO | 25–30 | 18,520 | 55,765 | 33,055 | 86,050 |
| ERCO | 30–35 | 6,552 | 68,503 | 43,840 | 91,075 |
| ERCO | 35–40 | 868 | 77,625 | 56,703 | 90,741 |
| ERCO | 40–45 | 8 | 80,872 | 77,781 | 84,242 |
| NYIS | -20 – -15 | 66 | 20,277 | 17,094 | 24,105 |
| NYIS | -15 – -10 | 417 | 20,334 | 16,021 | 24,728 |
| NYIS | -10 – -5 | 1,448 | 18,915 | 0 | 24,206 |
| NYIS | -5–0 | 5,780 | 17,916 | 0 | 23,253 |
| NYIS | 0–5 | 9,714 | 17,090 | 12,110 | 22,741 |
| NYIS | 5–10 | 10,185 | 15,851 | 0 | 21,504 |
| NYIS | 10–15 | 9,698 | 14,980 | 10,731 | 20,586 |
| NYIS | 15–20 | 10,457 | 15,472 | 0 | 22,240 |
| NYIS | 20–25 | 12,082 | 18,222 | 10,779 | 28,287 |
| NYIS | 25–30 | 6,385 | 21,538 | 11,073 | 30,339 |
| NYIS | 30–35 | 1,545 | 24,608 | 12,858 | 30,919 |
| NYIS | 35–40 | 134 | 27,840 | 21,365 | 31,857 |
| NYIS | 40–45 | 7 | 28,321 | 27,641 | 29,255 |

**Reading it:** ERCO and NYIS show a U shape: demand is lowest around 10–20 °C and rises in both cold (heating) and hot (cooling) hours. CISO rises steadily with temperature; it has few cold hours, so cooling dominates. Bands with very few hours (e.g. CISO 45–50 °C, 1 hour) should not be over-interpreted.

**Known issue (EIA):** some hours report demand of 0 or near 0 MWh (NYIS min 0, CISO min 14 and 91). These are numeric values, so they are loaded as reported, not turned into NULL; they look like reporting errors and pull a band's minimum down, while the averages, built on thousands of hours, are barely affected.

**After cleaning (M3):** `sql/queries/demand_by_temperature_clean.sql` asks the same question on
`demand_clean` and `weather_clean`, keeping only trusted values (flags `ok`, `unusual_high`, `unusual_low`):

```bash
sqlite3 -header -column data/grid.db < sql/queries/demand_by_temperature_clean.sql
```

Only six bands change; every other row is identical to the table above. The cleaning step removes 15 hours
(the 0 and near-0 MWh readings), every band minimum becomes plausible, and no average moves by more than 0.5 %:

| respondent | band (°C) | hours (raw → clean) | avg demand (MWh, raw → clean) | min (MWh, raw → clean) |
|---|---|---|---|---|
| CISO | 10–15 | 17,082 → 17,080 | 22,939 → 22,942 | 91 → 12,197 |
| CISO | 15–20 | 21,593 → 21,592 | 24,531 → 24,532 | 14 → 12,789 |
| NYIS | -10 – -5 | 1,448 → 1,442 | 18,915 → 18,994 | 0 → 14,923 |
| NYIS | -5–0 | 5,780 → 5,777 | 17,916 → 17,925 | 0 → 13,242 |
| NYIS | 5–10 | 10,185 → 10,184 | 15,851 → 15,853 | 0 → 11,699 |
| NYIS | 15–20 | 10,457 → 10,455 | 15,472 → 15,475 | 0 → 10,856 |

This confirms the known issue above: the bad readings distorted band minimums, not the U-shaped pattern.
