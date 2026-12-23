# Pipeline — Electricity Demand & Weather

Milestone M5 · Runner: [`src/run_pipeline.py`](../src/run_pipeline.py) · Monitor: [`src/monitor.py`](../src/monitor.py) ·
Schedule: [`ops/`](../ops/)

## 1. The graph

```mermaid
flowchart LR
    A[EIA API] --> I[ingest.py]
    B[Open-Meteo API] --> I
    I -->|data/raw/| L[load.py]
    L -->|M2 tables| C[clean.py]
    C -->|cleaned layer| S[build_serving.py]
    S -->|serving layer| T[build_training.py]
    T -->|training_day| VT[validate_training.py]
    VT --> V[validate.py]
    V --> TM[train_model.py]
    TM -->|model + card| MD[(models/)]
    R[run_pipeline.py] -.runs in order.-> I & L & C & S & T & VT & V & TM
    R -.one row per step.-> G[(data/pipeline_log.db)]
    M[monitor.py] -.reads.-> G
```

| Step | Input | Output | Rebuildable from |
|---|---|---|---|
| `ingest.py --run-time T` | EIA and Open-Meteo APIs; newest landed files (to find where to start) | new JSON files in `data/raw/eia/`, `data/raw/open_meteo/` | the APIs (both keep their full history, §2) |
| `load.py` | every file in `data/raw/` | M2 tables (`region`, `series_type`, `location`, `demand`, `weather`, `quarantine`) in `data/grid.db` | `data/raw/` alone |
| `clean.py` | M2 tables, `data/mappings/*.csv` | cleaned layer (`demand_clean`, `weather_clean`, mapping tables, views) | M2 tables |
| `build_serving.py` (M6) | cleaned layer | serving layer (`fact_region_hour`, `fact_region_day`, `dim_date`, `dim_region`) | cleaned layer |
| `build_training.py` (M7) | serving layer | `training_day`, one row per region and target day | serving layer |
| `validate_training.py` (M7) | `training_day`, serving layer | STOP checks on the training table; exit 1 on any failure | — (reads only) |
| `validate.py --run-time T` | cleaned layer, serving layer, M2 tables | PASS / WARN / STOP report; exit 1 on any STOP | — (reads only; volume history in `pipeline_log.db`) |
| `train_model.py` (M7) | `training_day`, serving layer (read-only); the run id from the runner | `models/ridge_day_ahead.joblib`, `models/ridge_day_ahead.json` | `training_day` and the serving layer |

`run_pipeline.py` runs the eight steps as separate processes and stops at the first failure. `monitor.py` runs on its
own schedule and reads the run log and the database read-only. Only `load.py` may create `data/grid.db`; every other
step refuses a missing file (`connect(create=False)` in `src/db.py`).

## 2. Design decisions

| Decision | Our choice | Why |
|---|---|---|
| Ingestion: where each run starts (EIA) | Per region: the newest hour with a demand (D) value in that region's newest landed run, minus the overlap (`START_DATE` if nothing has landed). Ends at the hour of `--run-time`. No catch-up limit. | Starting from the data, not the retrieval time, closes any gap: the first incremental run (28 Nov 17:12 UTC) requested 2026-09-28T23 … 2026-11-28T17 and filled 1 Oct–28 Nov (+8,408 demand rows) on its own. D decides the start, not DF, because DF can be published ahead of or behind D. EIA returns pages of 5,000 rows, so a gap of any length is fetched in one run; a window with no new rows yet is not an error. |
| Ingestion: where each run starts (Open-Meteo) | Per location: the last hour with a value in the newest landed file, minus the overlap (`START_DATE` if nothing has landed). Ends on the day before `--run-time`. | Starting from the data, not the retrieval time, closes any gap: the first incremental run (27 Nov) requested 20 Sep–26 Nov and filled 1 Oct–26 Nov (+4,104 rows) on its own. The run-time day is never requested because the archive fills it with forecast values, including hours after the run time. |
| Overlap (EIA) | 48 hours (`EIA_OVERLAP_HOURS` in `src/ingest.py`) | At retrieval the newest D hour was at most 1.7 h old and DF at most 7.4 h old; EIA revised 20 D values after they first appeared, the oldest 12.6 h after the hour (delay table below, 75 runs on Esma's laptop). 48 h covers both with a wide margin at no extra request: 48 h × 2 series is 96 rows per region, still one page. The guarded upsert (`>` on `retrieved_at`, `src/load_eia.py`) makes re-fetched hours update, never duplicate. |
| Overlap (Open-Meteo) | 10 days (`OPEN_METEO_OVERLAP_DAYS` in `src/ingest.py`) | Values older than 8 days never changed between two retrievals, and the reanalysis (ERA5) lags ~6 days (delay table below). 10 days covers both with a margin; the cost is 240 extra hours per location per run. |
| Loading | full reload of every raw file, every run | Simplest correct choice: the guarded upsert (next row) makes reloading idempotent, so there is no manifest to keep in step. Cost: about 280 files and 20 s per run today; the files grow by about 6 per run, so this stays cheap for months. |
| Version rule | retrieved_at | Neither source has a version stamp, so the file's UTC retrieval time is used. Guarded upsert `WHERE excluded.retrieved_at > <table>.retrieved_at` (weather and location: `src/load_weather.py`). Shown in the "old file re-loaded" drill. |
| Cleaning | full rebuild | Flags are always computed on the whole history, so batch boundaries cannot change them. Consequence: old flags can change as history grows — after adding 1 Oct–26 Nov weather, CISO's `unusual_high` temperature hours went from 64 to 76 because the median and MAD moved. |
| The clock | `--run-time`, default now (UTC) | `run_pipeline.py` reads the clock once and passes it to `ingest.py` (where to stop) and `validate.py` (freshness). `datetime.now()` appears elsewhere only in log timestamps and in `monitor.py`, which watches from outside. A past run time replays a run: `python src/run_pipeline.py --run-time 2026-11-20T08:10Z`. |
| Training the model (M7) | `train_model.py` runs on **every** pipeline run, as the last step | The card must describe the data it stands next to: it carries the id of the run that built the training table, and new days join the end of the test window. The step takes well under a minute and has no randomness, so the same data gives the same card. The price is waste: `training_day` gains one day per region per day, while the pipeline runs hourly. The training window is fixed (up to 2025-09-30), so a new run re-evaluates the model on more days; it does not learn from them. If the step became slow, we would move it to one run a day. Because the model does not learn from new days on its own, the end of the training window has to be moved forward by hand, for example once a year, together with a new test set. |

### How late our data arrives

#### EIA

Measured with `python src/eia_lateness.py`, which reads only the landed raw files (the database keeps only the newest
version of each hour; the raw files keep every version we retrieved). Measured on the raw files of the backup schedule
(Tuba's laptop, same code), whose runs stop at 2026-11-29 10:10 UTC when it lost its internet connection.

| Evidence | Result |
|---|---|
| Newest hour with a value at retrieval, 21 runs, 2026-11-28 17:12 … 2026-11-29 10:10 UTC | D: 1.2–1.4 h behind the retrieval in all three regions. DF: median 0.2 h; max 2.2 h (CISO), 4.2 h (ERCO), 5.2 h (NYIS). |
| Same hour re-fetched by later runs (48 h overlap), 980–1,000 comparisons per region and series | 0 values changed; 0 hours went from NULL to a value. |
| **Re-measured on the submitted machine** (Esma's laptop, 75 runs, 2026-11-28 17:17 … 2026-12-02 07:42 UTC) | D: 0.7–1.7 h behind the retrieval. DF: median 0.4 h, max 4.4 h (CISO), 6.4 h (ERCO), 7.4 h (NYIS). **Revisions: CISO D 18 values (oldest 12.6 h after the hour), ERCO D 1 and NYIS D 1 (2.4 h); DF none.** All inside the 48 h overlap. |
| 28–30 Sep (49 hours) retrieved on 2026-10-10 and again on 2026-11-28 (`--since 2026-10-10`) | 0 of 294 values (49 h × 3 regions × 2 series) changed after two months. |

```text
21 EIA runs since 2026-11-28 (2026-11-28T17:12Z .. 2026-11-29T10:10Z)

1) Lateness: hours from retrieval back to the newest hour with a value
   region series  runs   min h  median h   max h
   CISO   D         21     1.2       1.2     1.4
   CISO   DF        21    -0.8       0.2     2.2
   ERCO   D         21     1.2       1.2     1.4
   ERCO   DF        21    -0.8       0.2     4.2
   NYIS   D         21     1.2       1.2     1.4
   NYIS   DF        21    -0.8       0.2     5.2

2) Do values change after they first appear? (same hour, consecutive runs)
   region series  compared  changed  oldest change h  NULL->value
   CISO   D            980        0                -            0
   CISO   DF          1000        0                -            0
   ERCO   D            980        0                -            0
   ERCO   DF           995        0                -            0
   NYIS   D            980        0                -            0
   NYIS   DF           991        0                -            0
```

So D arrives about an hour after the hour ends, in every region. DF is usually there up to the run hour (our window
ends there) but sometimes lags by a few hours. The negative minimum (−0.8 h) comes from one test run made with
`--run-time 2026-11-28T18:00Z` at 17:14 UTC, so its window ended after the retrieval. We saw no revisions, neither
within 48 h nor after two months. What we could not measure: DF over a full day (our runs cover 17 hours), and
revisions of hours older than 48 h other than 28–30 Sep.

Re-run on the submitted machine for the longer run log (`python src/eia_lateness.py`, 2026-12-02):

```text
75 EIA runs since 2026-11-28 (2026-11-28T17:17Z .. 2026-12-02T07:42Z)

1) Lateness: hours from retrieval back to the newest hour with a value
   region series  runs   min h  median h   max h
   CISO   D         75     0.7       1.4     1.7
   CISO   DF        75     0.3       0.4     4.4
   ERCO   D         74     0.7       1.4     1.7
   ERCO   DF        74     0.3       0.4     6.4
   NYIS   D         74     0.7       1.4     1.7
   NYIS   DF        74     0.3       0.4     7.4

2) Do values change after they first appear? (same hour, consecutive runs)
   region series  compared  changed  oldest change h  NULL->value
   CISO   D           3626       18             12.6            0
   CISO   DF          3672        0                -            0
   ERCO   D           3577        1              2.4            0
   ERCO   DF          3590        0                -            0
   NYIS   D           3577        1              2.4            0
   NYIS   DF          3569        0                -            0
```

Over four days EIA did revise recent actual demand: 20 values, all within 12.6 h of the hour, mostly in CISO. This is
what the overlap is for: each revised hour was re-fetched by a later run and the guarded upsert stored the new value.
A 1–2 h overlap (enough for the delay alone) would have missed most of them.

#### Open-Meteo
| Evidence | Result |
|---|---|
| Same period (2019-01-01 … 2026-09-30) retrieved on 2026-10-08 and 2026-10-24, compared per (location, hour) | 0 of 203,760 values changed in temperature, humidity or precipitation. Every hour was already ≥ 8 days old at the first retrieval. |
| Request up to "today", measured 2026-11-27 17:32 UTC | The default archive returns complete values up to 2026-11-27 23:00 UTC, i.e. 5.5 hours **after** the measurement: the most recent hours are forecast values, not observations. |
| Same window with `models=era5` | ERA5 ends on 2026-11-21 23:00 UTC: the reanalysis lags 5.8 days. |

So Open-Meteo data has no delay in the usual sense (it is always "there"), but the most recent days are provisional. We never request the run-time day, and every run re-fetches the last 10 days so that provisional values are replaced by later versions (newest `retrieved_at` wins). What we could not measure: how often values *younger* than 8 days change.

### The source's memory

#### EIA

EIA's hourly balancing-authority data (Form EIA-930) go back to 1 July 2015; our `START_DATE` is 2019-01-01, so every
hour we use can be fetched again at any time. An outage of any length is recovered by the next run: it starts 48 h
before the last landed D hour, and EIA's paging returns the whole gap in one run (the first incremental run filled
two months; the missed-runs drill filled 3 hours). What an outage can lose is intermediate versions: if EIA corrects
a value while we are down, we only ever see the corrected one (we observed corrections up to 12.6 h after the hour, see above, all inside the 48 h overlap). If
`data/raw/eia/` is lost, the next run falls back to a full fetch from `START_DATE`: slow, but nothing is lost.
How we notice: a failed or rejected request makes `ingest.py` exit 1, so the runner stops and the run log names the
step (credential drill); missed runs show as gaps and incomplete demand hours in `monitor.py`. A region that stops
publishing does not fail a run (no new rows is allowed), so it shows only in freshness (`validate.py` WARN,
`monitor.py` ALARM after 24 h).

#### Open-Meteo
The historical archive goes back to 1940, so an outage of any length can be recovered: the next run asks from the last landed hour, whatever its age. A very long outage is caught up in chunks of at most `OPEN_METEO_MAX_CATCHUP_DAYS` (3,650 days) per run. A stopped Open-Meteo feed would show in freshness from the run time and in completeness (`monitor.py`); a failed request makes `ingest.py` exit 1.

## 3. Operations

- **Run by hand:** `python src/run_pipeline.py` (fetch, load, clean, validate). Add `--skip-ingest` to rebuild from
  landed raw files without calling any API, `--run-time 2026-11-20T08:10Z` to run as of another time.
- **Rebuild from scratch:** delete `data/grid.db`, then `python src/run_pipeline.py --skip-ingest`. The run log
  (`data/pipeline_log.db`) is a separate file, so a rebuild never deletes the run history.
- **Backfill after an outage:** nothing to do: the next run starts from the last landed hour minus the overlap
  (EIA 48 h, Open-Meteo 10 days), whatever its age.
- **Exit codes:** 0 success · 1 a step failed (closing line and run log name the step) · 2 bad arguments ·
  75 another run is in progress (`data/pipeline.lock`; a lock older than 2 h is treated as left by a crash and removed) ·
  124 a step timed out (ingest, load, clean 1,800 s; validate 600 s; about 5× the slowest run we saw).
- **Logs:** every step's output goes to `logs/pipeline.log` (scheduled runs, via `ops/run_pipeline.bat`) and its last
  line to the run log; `monitor.py` writes to `logs/monitor.log`. Both `logs/` and the run log are git-ignored.
- **Check health:** `python src/monitor.py` (exit 1 on any ALARM); `python ops/run_log_summary.py` for the run log.

## 4. Evidence

### The schedule

- **Machine:** Esma's Windows laptop (repository folder on the desktop), Task Scheduler. A second copy of the same
  schedule ran on Tuba's laptop as a backup; the evidence in this report comes from Esma's laptop only.
- **Interval:** hourly, at minute 26 (EIA demand is hourly). Task settings: start a missed run when the machine is
  available again, never start a second instance, stop a run after 2 h.
- **Files:** [`ops/task_scheduler.xml`](../ops/task_scheduler.xml) (the exported task) calls
  [`ops/run_pipeline.bat`](../ops/run_pipeline.bat), which runs the venv's Python with UTF-8 output and appends to
  `logs/pipeline.log`. `monitor.py` has its own hourly task at minute 41 ([`ops/run_monitor.bat`](../ops/run_monitor.bat)),
  so it still reports when the pipeline stops running.
- **Started:** 2026-11-28 17:26 UTC. We started the schedule late (one day before the due date); with the
  instructor's permission the run log was extended and this evidence updated on 2026-12-02 (tag `m5b`, no code
  changes after `m5`).

### The run log

`python ops/run_log_summary.py` (the SQL is in the script; scheduled runs are the ones at minute 26), on 2026-12-02
(tag `m5b`):

```text
first run 2026-11-28T16:50Z | last run 2026-12-02T07:42Z | runs 95 (scheduled 79) | days 5 | failed runs 20

scheduled runs per day (UTC):
  2026-11-28    7 runs  0 failed
  2026-11-29   21 runs  1 failed
  2026-11-30   24 runs  1 failed
  2026-12-01   20 runs  6 failed
  2026-12-02    7 runs  7 failed

failed steps:
  2026-11-28T18:40Z  src/ingest.py    exit 1    AuthError: authentication failed (HTTP 403) for https://api.eia.gov/v2/electricity/rto/region-data/data/
  2026-11-28T18:40Z  src/ingest.py    exit 1    AuthError: authentication failed (HTTP 403) for https://api.eia.gov/v2/electricity/rto/region-data/data/
  2026-11-28T18:48Z  src/clean.py     exit 1    ERROR: IntegrityError: drill: injected failure
  2026-11-28T18:50Z  src/load.py      exit 124  timeout after 5 s
  2026-11-29T01:26Z  src/ingest.py    exit 1    Open-Meteo: 2 files, 528 records - 1 FAILED
  2026-11-30T01:26Z  src/ingest.py    exit 1    Open-Meteo: 2 files, 528 records - 1 FAILED
  2026-12-01T00:26Z  src/ingest.py    exit 1    Open-Meteo: 0 files, 0 records - 3 FAILED
  2026-12-01T01:26Z  src/ingest.py    exit 1    Open-Meteo: 1 files, 288 records - 2 FAILED
  2026-12-01T15:40Z  src/ingest.py    exit 1    Open-Meteo: 3 files, 792 records - OK
  2026-12-01T20:26Z  src/ingest.py    exit 1    Open-Meteo: 0 files, 0 records - 3 FAILED
  ... (one row per hour, same message) ...
  2026-12-02T06:26Z  src/ingest.py    exit 1    Open-Meteo: 0 files, 0 records - 3 FAILED
```

Seventy-nine scheduled runs over 3.6 days (2026-11-28 17:26 → 2026-12-02 06:26 UTC), on five UTC dates; not the
seven days the brief asks for, because we started late. Failures and causes (20 runs):

- **Drills (4):** credential (run twice), step that fails, step that hangs.
- **Open-Meteo requests failing (4 runs: 29 Nov, 30 Nov, 1 Dec 00:26 and 01:26 UTC):** some or all of the three
  weather requests failed; each next run succeeded and re-fetched the hours.
- **Internet outage (11 runs, 2026-12-01 20:26 → 2026-12-02 06:26 UTC):** the laptop lost its connection overnight.
  Every scheduled run failed in `ingest.py` with exit 1 and stopped before `load.py`, so the database kept its last
  good state. `monitor.py` reported it (below); once the connection was back, one run (2026-12-02 07:39 UTC,
  `Start-ScheduledTask`) fetched the missing 12 hours and all checks except the drill gap returned to PASS.
- **One run by hand (2026-12-01 15:40 UTC)** failed in `ingest.py` although Open-Meteo succeeded; the run log keeps only
  a step's last output line, so the cause is in `logs/pipeline.log` (the EIA part of that run).

Before and after the internet outage:

```text
monitor.py | now 2026-12-02T07:37Z
ALARM  last fully successful run                    2026-12-01T19:26Z, 12.2 h ago (limit 3 h)
ALARM  no gaps between runs over 7 days             2026-11-29T12:26Z -> 2026-11-29T15:38Z (3.2 h)
ALARM  demand complete for every hour (calendar)    1 hours with < 3 regions: 2026-12-01T19:00Z (0)
PASS   weather complete for every hour (calendar)   3 locations in all 72 hours 2026-11-27T08:00Z .. 2026-11-30T07:00Z
PASS   every feed fresh relative to now             D <= 24 h, weather <= 72 h old

2 PASS · 3 ALARM
```

```text
monitor.py | now 2026-12-02T07:41Z
PASS   last fully successful run                    2026-12-02T07:39Z, 0.0 h ago (limit 3 h)
ALARM  no gaps between runs over 7 days             2026-11-29T12:26Z -> 2026-11-29T15:38Z (3.2 h)
PASS   demand complete for every hour (calendar)    3 regions in all 72 hours 2026-11-28T20:00Z .. 2026-12-01T19:00Z
PASS   weather complete for every hour (calendar)   3 locations in all 72 hours 2026-11-27T08:00Z .. 2026-11-30T07:00Z
PASS   every feed fresh relative to now             D <= 24 h, weather <= 72 h old

4 PASS · 1 ALARM
```

### Missed runs

**Deliberate (drill).** After the scheduled run at 2026-11-29 12:26 UTC we disabled the task
(`Disable-ScheduledTask -TaskName "DSE Pipeline"`), so the runs at 13:26, 14:26 and 15:26 never happened. At 15:37 we ran
`monitor.py` (with `--demand-lag-hours 1`, so the newest hours count), then re-enabled the task and started it
(`Enable-ScheduledTask`, `Start-ScheduledTask`), and ran `monitor.py` again after that run.

Before the recovery run:

```text
monitor.py | now 2026-11-29T15:37Z
ALARM  last fully successful run                    2026-11-29T12:26Z, 3.2 h ago (limit 3 h)
PASS   no gaps between runs over 7 days             none over 2.5 h since 2026-11-22T15:37Z
ALARM  demand complete for every hour (calendar)    3 hours with < 3 regions: 2026-11-29T12:00Z (0), 2026-11-29T13:00Z (0), 2026-11-29T14:00Z (0)
PASS   weather complete for every hour (calendar)   3 locations in all 72 hours 2026-11-24T16:00Z .. 2026-11-27T15:00Z
PASS   every feed fresh relative to now             D <= 24 h, weather <= 72 h old

3 PASS · 2 ALARM
```

After the recovery run (run time 15:38 UTC):

```text
monitor.py | now 2026-11-29T15:42Z
PASS   last fully successful run                    2026-11-29T15:38Z, 0.1 h ago (limit 3 h)
ALARM  no gaps between runs over 7 days             2026-11-29T12:26Z -> 2026-11-29T15:38Z (3.2 h)
PASS   demand complete for every hour (calendar)    3 regions in all 72 hours 2026-11-26T15:00Z .. 2026-11-29T14:00Z
PASS   weather complete for every hour (calendar)   3 locations in all 72 hours 2026-11-24T16:00Z .. 2026-11-27T15:00Z
PASS   every feed fresh relative to now             D <= 24 h, weather <= 72 h old

4 PASS · 1 ALARM
```

Completeness before → after: demand hours 12:00, 13:00 and 14:00 UTC had 0 of 3 regions, afterwards 3 of 3; nothing was
lost, because the run started 48 h before the last landed EIA hour. The gap stays an ALARM for seven days: it is the
record that runs were missed, not a fault.

**Real (not planned).** The scheduled run at 2026-11-29 01:26 UTC failed in `ingest.py`
(`Open-Meteo: 2 files, 528 records - 1 FAILED`, exit 1); the runner stopped before `load.py`. The next run (02:26)
succeeded and, because both sources are fetched with an overlap, re-fetched the hours the failed run would have brought.

**Every monitor check shown to ALARM.** Last success and completeness: the "before" output above. Gaps: the "after"
output. Freshness: checking as of a later time, `python src/monitor.py --now 2026-12-03T12:00Z`:

```text
monitor.py | now 2026-12-03T12:00Z
ALARM  last fully successful run                    2026-11-29T15:38Z, 92.4 h ago (limit 3 h)
ALARM  no gaps between runs over 7 days             2026-11-29T12:26Z -> 2026-11-29T15:38Z (3.2 h)
ALARM  demand complete for every hour (calendar)    72 hours with < 3 regions: 2026-11-30T01:00Z (0), ... 67 more
ALARM  weather complete for every hour (calendar)   61 hours with < 3 locations: 2026-11-29T00:00Z (0), ... 56 more
ALARM  every feed fresh relative to now             CISO D 2026-11-29T14:00Z, ERCO D 2026-11-29T14:00Z, NYIS D 2026-11-29T14:00Z, CISO weather 2026-11-28T23:00Z, ERCO weather 2026-11-28T23:00Z, NYIS weather 2026-11-28T23:00Z

0 PASS · 5 ALARM
```

### Drills

| Drill | Who | What we did | What the run log / runner / monitor showed |
|---|---|---|---|
| Credential failure | Esma | `$env:EIA_API_KEY = "wrong-key"` (overrides `.env` for one terminal only), then `python src/run_pipeline.py`. | EIA answered HTTP 403; `ingest.py` raised `AuthError` and exited 1; runner: `PIPELINE FAILED at src/ingest.py with exit code 1`, no later step ran. Run log: `2026-11-28T18:40Z src/ingest.py 1 AuthError: authentication failed (HTTP 403)`. The message names the URL only, never the key. |
| A step that fails | Esma | `python ops/drill_step_fail.py on` plants a trigger that aborts every insert into `demand_clean`; `python src/run_pipeline.py --skip-ingest`; then `... off`. | `clean.py`: `STATUS: FAILED - the cleaning run was rolled back; the cleaned layer is unchanged`, exit 1; runner stopped before `validate.py`. Run log: `2026-11-28T18:48Z src/clean.py 1 ERROR: IntegrityError: drill: injected failure`. The next scheduled run (19:26Z) succeeded. |
| A step that hangs | Esma | `$env:PIPELINE_TIMEOUT_SECONDS = "5"` (drill hook in `run_pipeline.py`, off by default) and `--skip-ingest`, so `load.py` cannot finish in time. | Runner killed `load.py` after 5 s: `PIPELINE FAILED at src/load.py with exit code 124`. Run log: `2026-11-28T18:50Z src/load.py 124 timeout after 5 s`. `load.py` writes in one transaction, so the killed run left the database unchanged; the next scheduled run passed `validate.py` with 0 STOP. |
| Two runs at once | Esma | Two terminals, `python src/run_pipeline.py --skip-ingest` in both, the second started while the first was running. | Second: `Another pipeline run is in progress (pipeline.lock exists). Nothing was run.`, exit 75, no row in the run log. The first finished normally (`PIPELINE OK`). |
| Missed runs | Esma | Task disabled after the 12:26 UTC run; 13:26, 14:26, 15:26 missed; re-enabled and started at 15:38. | `monitor.py` before: ALARM last success (3.2 h) and completeness (3 demand hours with 0 regions); after: gap ALARM 12:26 → 15:38 (3.2 h), completeness PASS. Run log: no rows between 12:26 and 15:38. Full outputs under Missed runs. |
| An old file re-loaded | İrem | On a copy of the database and raw folder (`/tmp/m5_drill`): a fake NYIS file with 99.9 °C at 2026-09-25 12:00 UTC, loaded first with an older stamp (`20261001T000000Z`), then with a newer one (`20261231T000000Z`). | Before: 12.9 °C from `20261127T181404Z_NYIS.json`. Older stamp: still 12.9 °C, same file — the old file could not undo the newer value. Newer stamp (control): 99.9 °C. The newest `retrieved_at` wins whatever the load order; the real database was not touched. |

### monitor.py on the day we tagged

Output on 2026-12-02 (tag `m5b`), after the recovery run:

```text
monitor.py | now 2026-12-02T07:41Z
PASS   last fully successful run                    2026-12-02T07:39Z, 0.0 h ago (limit 3 h)
ALARM  no gaps between runs over 7 days             2026-11-29T12:26Z -> 2026-11-29T15:38Z (3.2 h)
PASS   demand complete for every hour (calendar)    3 regions in all 72 hours 2026-11-28T20:00Z .. 2026-12-01T19:00Z
PASS   weather complete for every hour (calendar)   3 locations in all 72 hours 2026-11-27T08:00Z .. 2026-11-30T07:00Z
PASS   every feed fresh relative to now             D <= 24 h, weather <= 72 h old

4 PASS · 1 ALARM
```

The one ALARM is the deliberate missed-run drill (12:26 → 15:38 UTC on 29 Nov); it stays for seven days by design.
The overnight outage did not create a gap, because failed runs are still runs; it showed as the last-success ALARM.

## 5. What can still go wrong
**EIA / demand (Tuba):**
- **The delay measurement covers 17 hours of runs**, not a full day, so DF may lag more at times of day we did not see.
- **A correction older than 48 h is missed.** EIA says it corrects anomalous values over time; the oldest correction we saw came 12.6 h after the hour, but
  a correction older than 48 h would never reach our database unless we re-fetch history from `START_DATE`.
- **The newest landed run decides the start**, as for Open-Meteo. If its D values were all NULL, the next run would
  fall back to a full fetch from `START_DATE` (slow, but correct).
- **A renamed or retired EIA respondent code** returns no rows without an error; only freshness would show it.

**Open-Meteo / weather (İrem):**
- **Provisional values younger than 8 days** may change in ways our 10-day overlap does not cover; we have not measured it.
- **The default archive model can change** (Open-Meteo's "best match" mixes models). A change would silently shift values; comparing two retrievals would only catch it inside the overlap window.
- **The newest landed file decides the start.** A file landed by hand with a later timestamp but less data could make the next run start too late. Files should only be landed by `ingest.py`.
- **Demand and weather end on different days by design** (weather up to the day before the run time, demand up to the run time), so freshness and completeness use separate thresholds for each source.

**Runner, schedule, monitor (Esma):**
- **One laptop.** If it is off, nothing runs and `monitor.py` (same laptop) cannot raise its ALARM either; we only
  find out when someone looks. A check on a second machine would catch it.
- **An EIA window with no rows passes silently.** `ingest.py` treats an empty EIA answer as "nothing new" and exits 0;
  a stopped EIA feed shows only in freshness (`validate.py` WARN, `monitor.py` ALARM after 24 h).
- **A killed run can leave its lock.** A lock younger than 2 h blocks every run until it expires (exit 75); runs in
  that window are missed and show as a gap.
- **Two copies of the schedule** (Esma, Tuba) fetch independently; their databases differ slightly and cannot be
  merged, so the report uses one of them.
- **Open-Meteo fails around 01:00 UTC more often than at other hours** (29 Nov, 30 Nov, 1 Dec). Each time the next
  run recovered; we have not found out why (possibly the archive's daily update).
- **A run fails as a whole when one source fails.** During the outage EIA data could not be loaded either, because
  `ingest.py` exits 1 and the runner stops; one source's outage delays the other.
- **Thresholds come from a few days of runs.** `DEMAND_LAG_HOURS = 12` and the volume factor 10 have not been tested
  against a slow EIA week (DF lagged up to 7.4 h); they may need to change after more evidence.
