"""Build the serving layer from the cleaned tables (Milestone M6).

Runs inside run_pipeline.py after clean.py and before validate.py:

    python src/build_serving.py

Every rule the M4 queries repeated is applied here, once:
  quality filter  a value is trusted when its cleaned value is not NULL (flags ok, unusual_*, forecast_mismatch)
  clock           UTC hours converted to each region's local date and hour with the time zone's rules (DST)
  coverage        is_valid_day is a column (>= DAILY_MIN_HOURS hours with both D and DF trusted); no day is dropped
  calendar        dim_date carries US federal holidays, working days and meteorological seasons

All serving tables are dropped and recreated in one transaction: a failure leaves the previous version in place.
No clock is needed: the same cleaned tables always give the same serving tables.

Drill switch (off by default, docs/design.md section 5): SERVING_DRILL=<name> breaks the build on purpose so that
each serving check in validate.py can be shown to fail once.
"""

import os
import sqlite3
import sys
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from pandas.tseries.holiday import USFederalHolidayCalendar

from db import DB_PATH, connect

# Each region's time zone: the place the data describes (EIA balancing authorities).
REGION_TZ = {"NYIS": "America/New_York", "ERCO": "America/Chicago", "CISO": "America/Los_Angeles"}
DAILY_MIN_HOURS = 20  # a local day counts when at least 20 hours have both D and DF trusted (M4 coverage rule)
SEASONS = {12: "winter", 1: "winter", 2: "winter", 3: "spring", 4: "spring", 5: "spring",
           6: "summer", 7: "summer", 8: "summer", 9: "autumn", 10: "autumn", 11: "autumn"}
DRILL = os.environ.get("SERVING_DRILL", "")  # '' in normal runs
DRILLS = {"", "drop_flagged", "between_join", "short_calendar", "ok_only_day"}

DROP_SQL = ["DROP TABLE IF EXISTS fact_region_day", "DROP TABLE IF EXISTS fact_region_hour",
            "DROP TABLE IF EXISTS dim_date", "DROP TABLE IF EXISTS dim_region"]

CREATE_SQL = [
    """
    -- Grain: one row per region (balancing authority).
    -- Every attribute is type 1 (overwritten); docs/design.md section 3.
    CREATE TABLE dim_region (
        region_key       INTEGER PRIMARY KEY,   -- same key as the core region table
        respondent       TEXT NOT NULL UNIQUE,  -- EIA code, e.g. NYIS
        respondent_name  TEXT,
        time_zone        TEXT NOT NULL,         -- IANA name, used to build local dates and hours
        location_key     INTEGER NOT NULL,      -- the weather point that represents the region
        location_code    TEXT NOT NULL,
        city             TEXT NOT NULL,
        latitude         REAL,
        longitude        REAL
    ) STRICT""",
    """
    -- Grain: one row per local calendar day (all regions share it; the day is local to each region's facts).
    CREATE TABLE dim_date (
        date_key        INTEGER PRIMARY KEY,   -- 20261129
        local_date      TEXT NOT NULL UNIQUE,  -- '2026-11-29'
        year            INTEGER NOT NULL,
        month           INTEGER NOT NULL,
        day             INTEGER NOT NULL,
        weekday         TEXT NOT NULL,         -- 'Mon' .. 'Sun'
        is_weekend      INTEGER NOT NULL,
        is_holiday      INTEGER NOT NULL,      -- US federal holiday (observed date)
        holiday_name    TEXT,
        is_working_day  INTEGER NOT NULL,
        season          TEXT NOT NULL          -- meteorological: winter = Dec-Feb, ...
    ) STRICT""",
    """
    -- Grain: one row per region per UTC hour in which EIA reported demand (D) or its forecast (DF).
    CREATE TABLE fact_region_hour (
        region_key      INTEGER NOT NULL,
        period_utc      TEXT NOT NULL,         -- the hour, UTC (as in the core tables)
        date_key        INTEGER NOT NULL,      -- the region's local date of that hour
        local_hour      INTEGER NOT NULL,      -- 0..23, the region's local clock (DST applied)
        has_actual      INTEGER NOT NULL,      -- a D row exists in demand_clean
        has_forecast    INTEGER NOT NULL,      -- a DF row exists in demand_clean
        demand_mwh      REAL,                  -- trusted D, else NULL                     (additive)
        demand_flag     TEXT,
        forecast_mwh    REAL,                  -- trusted DF, else NULL                    (additive)
        forecast_flag   TEXT,
        abs_pct_error   REAL,                  -- |DF - D| / D * 100, both trusted         (non-additive)
        temperature_c   REAL,                  -- trusted temperature of the region's city (non-additive)
        humidity_pct    REAL,                  -- trusted relative humidity                (non-additive)
        precip_mm       REAL                   -- trusted precipitation                    (additive)
    ) STRICT""",
    """
    -- Grain: one row per region per local calendar day.
    -- Means are not stored: each one is a sum with its count, so it can be recomputed at any coarser grain.
    CREATE TABLE fact_region_day (
        region_key          INTEGER NOT NULL,
        date_key            INTEGER NOT NULL,
        expected_hours      INTEGER NOT NULL,  -- 23, 24 or 25: hours in that local day (DST)
        hours_present       INTEGER NOT NULL,  -- rows of fact_region_hour in the day      (additive)
        demand_hours        INTEGER NOT NULL,  -- hours with trusted D                     (additive)
        demand_sum_mwh      REAL,              -- sum of trusted D = daily energy          (additive)
        demand_max_mwh      REAL,              -- peak hour                                (non-additive; MAX rolls up)
        pair_hours          INTEGER NOT NULL,  -- hours with trusted D and DF              (additive)
        ape_sum             REAL,              -- sum of abs_pct_error; MAPE = ape_sum / pair_hours
        error_sum_mwh       REAL,              -- sum of DF - D; bias = error_sum_mwh / pair_hours
        temp_hours          INTEGER NOT NULL,  -- hours with trusted temperature           (additive)
        temp_sum_c          REAL,              -- mean temperature = temp_sum_c / temp_hours
        temp_max_c          REAL,              -- daily maximum                            (non-additive; MAX rolls up)
        is_valid_day        INTEGER NOT NULL   -- pair_hours >= 20: the coverage rule, kept as a column
    ) STRICT""",
]

DIM_REGION_SQL = """
INSERT INTO dim_region (region_key, respondent, respondent_name, time_zone, location_key, location_code,
                        city, latitude, longitude)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
"""
REGIONS_SQL = """
SELECT r.region_key, r.respondent, r.respondent_name, l.location_key, l.location_code, m.city,
       l.latitude, l.longitude
FROM region r
JOIN map_region_location m ON m.region_key = r.region_key
JOIN location l ON l.location_key = m.location_key
ORDER BY r.region_key
"""
# One row per region and UTC hour, D and DF side by side (roles from the mapping table, not hard-coded codes).
DEMAND_SQL = """
SELECT d.region_key, d.period_utc,
       MAX(m.role = 'actual'),   MAX(CASE WHEN m.role = 'actual'   THEN d.value_mwh END),
       MAX(CASE WHEN m.role = 'actual'   THEN d.value_mwh_flag END),
       MAX(m.role = 'forecast'), MAX(CASE WHEN m.role = 'forecast' THEN d.value_mwh END),
       MAX(CASE WHEN m.role = 'forecast' THEN d.value_mwh_flag END)
FROM demand_clean d
JOIN map_series_type m ON m.type_key = d.type_key
GROUP BY d.region_key, d.period_utc
ORDER BY d.region_key, d.period_utc
"""
WEATHER_SQL = """
SELECT m.region_key, w.observed_at, w.temperature_c, w.relative_humidity_pct, w.precipitation_mm
FROM weather_clean w
JOIN map_region_location m ON m.location_key = w.location_key
"""
INSERT_HOUR_SQL = """
INSERT INTO fact_region_hour (region_key, period_utc, date_key, local_hour, has_actual, has_forecast,
                              demand_mwh, demand_flag, forecast_mwh, forecast_flag, abs_pct_error,
                              temperature_c, humidity_pct, precip_mm)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""
INSERT_DATE_SQL = """
INSERT INTO dim_date (date_key, local_date, year, month, day, weekday, is_weekend, is_holiday, holiday_name,
                      is_working_day, season)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""
DAY_LENGTH_SQL = "CREATE TEMP TABLE day_length (region_key INTEGER, date_key INTEGER, hours INTEGER)"
INSERT_DAY_LENGTH_SQL = "INSERT INTO day_length (region_key, date_key, hours) VALUES (?, ?, ?)"
# pair hours and APE come from the hourly table; the drill 'ok_only_day' applies a stricter filter here only.
INSERT_DAY_SQL = """
INSERT INTO fact_region_day
SELECT h.region_key, h.date_key, dl.hours,
       COUNT(*),
       SUM(h.demand_mwh IS NOT NULL), SUM(h.demand_mwh), MAX(h.demand_mwh),
       SUM(h.abs_pct_error IS NOT NULL AND (? = 0 OR (h.demand_flag = 'ok' AND h.forecast_flag = 'ok'))),
       SUM(CASE WHEN ? = 0 OR (h.demand_flag = 'ok' AND h.forecast_flag = 'ok') THEN h.abs_pct_error END),
       SUM(CASE WHEN h.abs_pct_error IS NOT NULL THEN h.forecast_mwh - h.demand_mwh END),
       SUM(h.temperature_c IS NOT NULL), SUM(h.temperature_c), MAX(h.temperature_c),
       SUM(h.abs_pct_error IS NOT NULL) >= ?
FROM fact_region_hour h
JOIN day_length dl ON dl.region_key = h.region_key AND dl.date_key = h.date_key
GROUP BY h.region_key, h.date_key
"""
DATE_RANGE_SQL = "SELECT MIN(date_key), MAX(date_key) FROM fact_region_hour"


def parse_utc(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%dT%H:%MZ").replace(tzinfo=timezone.utc)


def date_key(d: date) -> int:
    return d.year * 10000 + d.month * 100 + d.day


def key_to_date(key: int) -> date:
    return date(key // 10000, key // 100 % 100, key % 100)


def day_hours(d: date, tz: ZoneInfo) -> int:
    """Hours in a local calendar day: 23 or 25 on DST change days, else 24."""
    start = datetime(d.year, d.month, d.day, tzinfo=tz).astimezone(timezone.utc)
    nxt = d + timedelta(days=1)
    end = datetime(nxt.year, nxt.month, nxt.day, tzinfo=tz).astimezone(timezone.utc)
    return round((end - start).total_seconds() / 3600)


def build(con: sqlite3.Connection) -> dict:
    regions = con.execute(REGIONS_SQL).fetchall()
    tz_by_key = {}
    for region_key, respondent, *_ in regions:
        if respondent not in REGION_TZ:
            raise ValueError(f"no time zone for region {respondent}: add it to REGION_TZ")
        tz_by_key[region_key] = ZoneInfo(REGION_TZ[respondent])

    # Weather by (region, UTC hour). Drill 'between_join': also match the next hour, as a BETWEEN would.
    weather = {}
    for region_key, observed_at, temp, rh, precip in con.execute(WEATHER_SQL):
        weather[(region_key, observed_at)] = (temp, rh, precip)

    hour_rows = []
    for region_key, period, has_d, d_val, d_flag, has_f, f_val, f_flag in con.execute(DEMAND_SQL):
        if DRILL == "drop_flagged" and d_flag not in (None, "ok"):
            continue  # drill: the quality filter as a WHERE, rows vanish
        utc = parse_utc(period)
        local = utc.astimezone(tz_by_key[region_key])
        ape = abs(f_val - d_val) / d_val * 100 if d_val is not None and f_val is not None and d_val > 0 else None
        matches = [period]
        if DRILL == "between_join":
            matches.append((utc + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%MZ"))
        for observed in matches:
            temp, rh, precip = weather.get((region_key, observed), (None, None, None))
            if observed != period and (region_key, observed) not in weather:
                continue
            hour_rows.append((region_key, period, date_key(local.date()), local.hour, has_d, has_f,
                              d_val, d_flag, f_val, f_flag, ape, temp, rh, precip))

    con.execute("BEGIN")
    try:
        for sql in DROP_SQL + CREATE_SQL:
            con.execute(sql)
        con.executemany(DIM_REGION_SQL, [(rk, resp, name, REGION_TZ[resp], lk, lc, city, lat, lon)
                                         for rk, resp, name, lk, lc, city, lat, lon in regions])
        con.executemany(INSERT_HOUR_SQL, hour_rows)

        first, last = con.execute(DATE_RANGE_SQL).fetchone()
        first_day, last_day = key_to_date(first), key_to_date(last)
        if DRILL == "short_calendar":
            last_day -= timedelta(days=1)  # drill: the calendar ends a day too early
        holidays = USFederalHolidayCalendar().holidays(start=first_day.isoformat(), end=last_day.isoformat(),
                                                       return_name=True)
        holiday_names = {ts.date(): name for ts, name in holidays.items()}
        date_rows, d = [], first_day
        while d <= last_day:
            weekend = d.weekday() >= 5
            name = holiday_names.get(d)
            date_rows.append((date_key(d), d.isoformat(), d.year, d.month, d.day, d.strftime("%a"),
                              int(weekend), int(name is not None), name, int(not weekend and name is None),
                              SEASONS[d.month]))
            d += timedelta(days=1)
        con.executemany(INSERT_DATE_SQL, date_rows)

        con.execute(DAY_LENGTH_SQL)
        lengths = []
        for region_key, tz in tz_by_key.items():
            d = first_day
            while d <= key_to_date(last):
                lengths.append((region_key, date_key(d), day_hours(d, tz)))
                d += timedelta(days=1)
        con.executemany(INSERT_DAY_LENGTH_SQL, lengths)
        ok_only = 1 if DRILL == "ok_only_day" else 0
        con.execute(INSERT_DAY_SQL, (ok_only, ok_only, DAILY_MIN_HOURS))
        con.execute("DROP TABLE temp.day_length")

        counts = {t: con.execute(sql).fetchone()[0] for t, sql in (
            ("dim_region", "SELECT COUNT(*) FROM dim_region"),
            ("dim_date", "SELECT COUNT(*) FROM dim_date"),
            ("fact_region_hour", "SELECT COUNT(*) FROM fact_region_hour"),
            ("fact_region_day", "SELECT COUNT(*) FROM fact_region_day"),
            ("valid days", "SELECT SUM(is_valid_day) FROM fact_region_day"))}
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    return counts


def main() -> int:
    if DRILL not in DRILLS:
        print(f"unknown SERVING_DRILL={DRILL!r}; known: {sorted(DRILLS - {''})}", file=sys.stderr)
        return 2
    if DRILL:
        print(f"WARNING: drill switch on: SERVING_DRILL={DRILL} (the serving layer is wrong on purpose)")
    con = connect(DB_PATH)
    con.isolation_level = None  # explicit BEGIN / COMMIT around the whole rebuild
    try:
        counts = build(con)
    except Exception as exc:  # report and exit non-zero; the previous serving tables are still in place
        print("STATUS: FAILED - the serving build was rolled back; the previous serving layer is unchanged")
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    finally:
        con.close()
    for name, n in counts.items():
        print(f"{name:<18} {n:>10,}")
    print("STATUS: COMPLETE")
    return 0


if __name__ == "__main__":
    sys.exit(main())
