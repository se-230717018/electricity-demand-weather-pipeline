"""
M7: STOP checks on training_day. Exit 1 if any check fails, so run_pipeline.py stops.

1. Every target row is a valid unit of the serving layer (fact_region_day, is_valid_day = 1).
2. Every feature comes from the day it claims (D-2, D-7, D-2 for weather).
3. One row per unit (region, target day).
"""
import sqlite3
import sys

from db import DB_PATH, connect

CHECKS = [
    ("training_day is not empty",
     "SELECT COUNT(*) = 0 FROM training_day"),
    ("every target row is a valid region-day of the serving layer",
     """SELECT COUNT(*) FROM training_day t
        LEFT JOIN fact_region_day f
               ON f.region_key = t.region_key AND f.date_key = t.target_date_key AND f.is_valid_day = 1
        WHERE f.region_key IS NULL"""),
    ("lag2_day = target_day - 2 days",
     "SELECT COUNT(*) FROM training_day WHERE lag2_day <> date(target_day, '-2 day')"),
    ("lag7_day = target_day - 7 days",
     "SELECT COUNT(*) FROM training_day WHERE lag7_day <> date(target_day, '-7 day')"),
    ("weather_day = target_day - 2 days",
     "SELECT COUNT(*) FROM training_day WHERE weather_day <> date(target_day, '-2 day')"),
    ("no feature day after the prediction time (D-1 10:00)",
     """SELECT COUNT(*) FROM training_day
        WHERE MAX(lag2_day, lag7_day, weather_day) >= date(prediction_time_local)"""),
    ("one row per region and target day",
     """SELECT COUNT(*) FROM (SELECT 1 FROM training_day
                              GROUP BY region_key, target_date_key HAVING COUNT(*) > 1)"""),
]


def main() -> int:
    con = connect(DB_PATH)
    failed = []
    try:
        for name, sql in CHECKS:
            try:
                bad = con.execute(sql).fetchone()[0]
            except sqlite3.OperationalError as e:   # e.g. training_day was never built
                print(f"STOP: cannot check training_day: {e}")
                return 1
            status = "ok" if bad == 0 else f"STOP ({bad} bad)"
            print(f"  {status:<14} {name}")
            if bad:
                failed.append(name)
    finally:
        con.close()
    if failed:
        print(f"STOP: training_day failed {len(failed)} check(s): {'; '.join(failed)}")
        return 1
    print(f"training_day: all {len(CHECKS)} checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
