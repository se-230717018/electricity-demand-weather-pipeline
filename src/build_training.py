"""
M7: serving layer -> training table (training_day).

One row per prediction: region x target local day D.
The prediction is made on D-1 at 10:00 local time, so every feature must be known then:
  - demand: D-2 is the latest complete day (D-1 is still running at 10:00, and EIA arrives late)
  - weather: D-2 observed temperature (D's own weather is NOT known; it is listed as removed in the report)
  - calendar: D's calendar (known in advance)
Each lagged feature stores the day it came from (lag2_day, lag7_day, weather_day),
so validate_training.py can check it against target_day.

One transaction: drop, recreate, insert, commit. A failure keeps the previous table.
Every value reaches SQL through a placeholder.
"""
import sqlite3
import sys

from db import DB_PATH, connect

MIN_HOURS = 20          # coverage rule (M4): a day counts only with >= 20 trusted hours
PREDICTION_HOUR = "10:00"  # local clock on D-1

CREATE_SQL = """
-- Grain: one row per region per target local day D (the prediction is made on D-1 at 10:00 local time).
-- Target: mean hourly trusted demand of D over the hours where both D and DF are trusted (>= 20 hours).
-- Every lagged feature records the day it came from (lag2_day, lag7_day, weather_day).
CREATE TABLE training_day (
    region_key            INTEGER NOT NULL,
    respondent            TEXT    NOT NULL,
    target_date_key       INTEGER NOT NULL,   -- dim_date key of D
    target_day            TEXT    NOT NULL,   -- D, region's local date
    prediction_time_local TEXT    NOT NULL,   -- D-1 10:00, region's local clock
    target_hours          INTEGER NOT NULL,   -- hours of D with trusted D and DF
    target_mwh            REAL    NOT NULL,   -- mean hourly actual demand of D        (the target)
    eia_df_mwh            REAL    NOT NULL,   -- mean hourly EIA day-ahead forecast, same hours (baseline only)
    lag2_day              TEXT    NOT NULL,   -- D-2
    lag2_mwh              REAL    NOT NULL,   -- mean hourly demand of D-2
    lag7_day              TEXT    NOT NULL,   -- D-7, same weekday
    lag7_mwh              REAL    NOT NULL,   -- mean hourly demand of D-7               (persistence baseline)
    weather_day           TEXT    NOT NULL,   -- D-2
    temp_mean_lag2        REAL    NOT NULL,   -- mean temperature of D-2, region's city
    temp_max_lag2         REAL    NOT NULL,   -- max temperature of D-2
    weekday               TEXT    NOT NULL,   -- calendar of D (known in advance)
    month                 INTEGER NOT NULL,
    season                TEXT    NOT NULL,
    is_holiday            INTEGER NOT NULL,
    is_working_day        INTEGER NOT NULL,
    PRIMARY KEY (region_key, target_date_key)
) STRICT
"""

INSERT_SQL = """
WITH day_stats AS (
    SELECT h.region_key, dd.local_date,
           SUM(h.demand_mwh IS NOT NULL AND h.forecast_mwh IS NOT NULL)          AS pair_n,
           AVG(CASE WHEN h.demand_mwh IS NOT NULL AND h.forecast_mwh IS NOT NULL
                    THEN h.demand_mwh END)                                       AS pair_actual,
           AVG(CASE WHEN h.demand_mwh IS NOT NULL AND h.forecast_mwh IS NOT NULL
                    THEN h.forecast_mwh END)                                     AS pair_forecast,
           SUM(h.demand_mwh IS NOT NULL)                                         AS demand_n,
           AVG(h.demand_mwh)                                                     AS demand_mean,
           SUM(h.temperature_c IS NOT NULL)                                      AS temp_n,
           AVG(h.temperature_c)                                                  AS temp_mean,
           MAX(h.temperature_c)                                                  AS temp_max
    FROM fact_region_hour h
    JOIN dim_date dd ON dd.date_key = h.date_key
    GROUP BY h.region_key, dd.local_date
)
INSERT INTO training_day
SELECT t.region_key, r.respondent, d.date_key, t.local_date,
       date(t.local_date, '-1 day') || ' ' || :prediction_hour,
       t.pair_n, t.pair_actual, t.pair_forecast,
       l2.local_date, l2.demand_mean,
       l7.local_date, l7.demand_mean,
       w.local_date, w.temp_mean, w.temp_max,
       d.weekday, d.month, d.season, d.is_holiday, d.is_working_day
FROM day_stats t
JOIN dim_region r ON r.region_key = t.region_key
JOIN dim_date d   ON d.local_date = t.local_date
-- "two days ago" and "a week ago" come from the calendar, not from the previous row
JOIN day_stats l2 ON l2.region_key = t.region_key AND l2.local_date = date(t.local_date, '-2 day')
JOIN day_stats l7 ON l7.region_key = t.region_key AND l7.local_date = date(t.local_date, '-7 day')
JOIN day_stats w  ON w.region_key  = t.region_key AND w.local_date  = date(t.local_date, '-2 day')
WHERE t.pair_n  >= :min_hours
  AND l2.demand_n >= :min_hours
  AND l7.demand_n >= :min_hours
  AND w.temp_n    >= :min_hours
"""

PARAMS = {"min_hours": MIN_HOURS, "prediction_hour": PREDICTION_HOUR}

PER_REGION_SQL = "SELECT respondent, COUNT(*) FROM training_day GROUP BY respondent ORDER BY respondent"
# Valid region-days of the serving layer that did not become a training row (printed, so the report can cite them).
DROPPED_SQL = """
SELECT r.respondent, d.local_date
FROM fact_region_day f
JOIN dim_date d   ON d.date_key = f.date_key
JOIN dim_region r ON r.region_key = f.region_key
WHERE f.is_valid_day = 1
  AND NOT EXISTS (SELECT 1 FROM training_day t
                  WHERE t.region_key = f.region_key AND t.target_date_key = f.date_key)
ORDER BY r.respondent, d.local_date
"""


def build(con: sqlite3.Connection) -> dict:
    candidates = con.execute(
        "SELECT COUNT(*) FROM fact_region_day WHERE is_valid_day = 1").fetchone()[0]
    con.execute("BEGIN")
    try:
        con.execute("DROP TABLE IF EXISTS training_day")
        con.execute(CREATE_SQL)
        con.execute(INSERT_SQL, PARAMS)
        rows, first, last = con.execute(
            "SELECT COUNT(*), MIN(target_day), MAX(target_day) FROM training_day").fetchone()
        if rows == 0:
            raise RuntimeError("training_day is empty")
        per_region = con.execute(PER_REGION_SQL).fetchall()
        dropped_days = con.execute(DROPPED_SQL).fetchall()
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")   # the previous training_day stays as it was
        raise
    return {"rows": rows, "first": first, "last": last,
            "valid_days": candidates, "dropped": candidates - rows,
            "per_region": per_region, "dropped_days": dropped_days}


def main() -> int:
    con = connect(DB_PATH)
    con.isolation_level = None  # explicit BEGIN / COMMIT around the whole rebuild
    try:
        s = build(con)
    except Exception as e:
        print(f"build_training FAILED, previous table kept: {e}")
        return 1
    finally:
        con.close()
    print("rows per region: " + " · ".join(f"{code} {n:,}" for code, n in s["per_region"]))
    by_region = {}
    for code, day in s["dropped_days"]:
        by_region.setdefault(code, []).append(day)
    for code, days in by_region.items():
        print(f"dropped {code}: {', '.join(days)}")
    # last line: run_pipeline.py logs it as the step's detail
    print(f"training_day: {s['rows']} rows, {s['first']} .. {s['last']} "
          f"({s['valid_days']} valid region-days, {s['dropped']} without complete D-2 / D-7 / weather)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
