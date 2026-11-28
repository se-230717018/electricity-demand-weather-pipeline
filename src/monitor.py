"""Checks from outside the pipeline (Milestone M5).

Reads the run log (data/pipeline_log.db) and the database (data/grid.db) read-only and reports what the
pipeline cannot report about itself: that it stopped running, that runs were missed, that data is missing
for good, or that a feed went quiet. Prints one line per check, PASS or ALARM, and exits 1 on any ALARM.

    python src/monitor.py                          # now = current UTC time
    python src/monitor.py --now 2026-11-20T09:30Z  # as if it were that time
"""

import argparse
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOG_DB = ROOT / "data" / "pipeline_log.db"
DB_PATH = ROOT / "data" / "grid.db"
TIME_FMT = "%Y-%m-%dT%H:%MZ"

# Thresholds. Each one with its reason (docs/pipeline.md, section 2).
STEPS_PER_FULL_RUN = 4        # ingest, load, clean, validate: a run counts as a success only if all four exit 0
LAST_SUCCESS_MAX_HOURS = 3    # the schedule is hourly: two missed runs plus one hour for a slow run
GAP_MAX_HOURS = 2.5           # one missed hourly run gives a 2 h gap and is tolerated; two or more raise an ALARM
GAP_LOOKBACK_DAYS = 7         # the evidence window M5 asks for (seven days of runs)
COMPLETENESS_HOURS = 72       # check the last three days of hours against a calendar
DEMAND_LAG_HOURS = 12         # EIA can publish an hour late; hours younger than this are not expected yet
WEATHER_LAG_HOURS = 48        # ingest asks Open-Meteo only up to the day before the run time
EXPECTED_REGIONS = 3          # NYIS, ERCO, CISO
EXPECTED_LOCATIONS = 3        # one representative city per region
DEMAND_FRESH_HOURS = 24       # same as validate.py: a day without actual demand means the EIA feed stopped
WEATHER_FRESH_HOURS = 72      # same as validate.py: 24-48 h is normal for weather (see WEATHER_LAG_HOURS)

# Every value reaches SQL through a placeholder; the SQL text is fixed.
LAST_SUCCESS_SQL = """
SELECT MAX(run_time) FROM (
    SELECT run_id, run_time FROM pipeline_run
    GROUP BY run_id
    HAVING COUNT(*) = ? AND MAX(exit_code) = 0 AND SUM(step = 'src/ingest.py') = 1)
"""
GAPS_SQL = """
WITH runs AS (SELECT DISTINCT run_time FROM pipeline_run WHERE run_time >= ? AND run_time <= ?)
SELECT previous_run, run_time, hours_since FROM (
    SELECT LAG(run_time) OVER (ORDER BY run_time) AS previous_run, run_time,
           ROUND((julianday(run_time) - julianday(LAG(run_time) OVER (ORDER BY run_time))) * 24, 1) AS hours_since
    FROM runs)
WHERE hours_since > ?
ORDER BY run_time
"""
DEMAND_COMPLETENESS_SQL = """
WITH RECURSIVE periods(p) AS (
    SELECT ?
    UNION ALL
    SELECT strftime('%Y-%m-%dT%H:%MZ', p, '+1 hour') FROM periods WHERE p < ?)
SELECT p, COUNT(d.region_key)
FROM periods
LEFT JOIN demand d ON d.period_utc = p AND d.value_mwh IS NOT NULL
     AND d.type_key = (SELECT type_key FROM series_type WHERE type_code = ?)
GROUP BY p
HAVING COUNT(d.region_key) < ?
ORDER BY p
"""
WEATHER_COMPLETENESS_SQL = """
WITH RECURSIVE periods(p) AS (
    SELECT ?
    UNION ALL
    SELECT strftime('%Y-%m-%dT%H:%MZ', p, '+1 hour') FROM periods WHERE p < ?)
SELECT p, COUNT(w.location_key)
FROM periods
LEFT JOIN weather w ON w.observed_at = p AND w.temperature_c IS NOT NULL
GROUP BY p
HAVING COUNT(w.location_key) < ?
ORDER BY p
"""
DEMAND_LATEST_SQL = """
SELECT r.respondent, MAX(d.period_utc)
FROM region r
LEFT JOIN demand d ON d.region_key = r.region_key AND d.value_mwh IS NOT NULL
     AND d.type_key = (SELECT type_key FROM series_type WHERE type_code = ?)
GROUP BY r.respondent ORDER BY 1
"""
WEATHER_LATEST_SQL = """
SELECT l.location_code, MAX(w.observed_at)
FROM location l
LEFT JOIN weather w ON w.location_key = l.location_key AND w.temperature_c IS NOT NULL
GROUP BY l.location_code ORDER BY 1
"""

results = []


def report(name, ok, detail):
    status = "PASS" if ok else "ALARM"
    results.append(status)
    print(f"{status:<5}  {name:<44} {detail}")


def fmt(t: datetime) -> str:
    return t.strftime(TIME_FMT)


def floor_hour(t: datetime) -> datetime:
    return t.replace(minute=0, second=0, microsecond=0)


def open_ro(path: Path) -> sqlite3.Connection:
    """Read-only: the monitor never changes what it watches, and never creates a missing file."""
    return sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)


def short_list(rows, limit=5):
    shown = ", ".join(f"{p} ({n})" for p, n in rows[:limit])
    return shown + (f", ... {len(rows) - limit} more" if len(rows) > limit else "")


def check_run_log(now: datetime) -> None:
    if not LOG_DB.is_file():
        report("last fully successful run", False, f"no run log at {LOG_DB.name}: the pipeline has never run")
        report("no gaps between runs", False, "no run log")
        return
    con = open_ro(LOG_DB)
    try:
        last = con.execute(LAST_SUCCESS_SQL, (STEPS_PER_FULL_RUN,)).fetchone()[0]
        if last is None:
            report("last fully successful run", False, "no run with all steps at exit code 0")
        else:
            age = (now - datetime.strptime(last, TIME_FMT).replace(tzinfo=timezone.utc)).total_seconds() / 3600
            report("last fully successful run", age <= LAST_SUCCESS_MAX_HOURS,
                   f"{last}, {age:.1f} h ago (limit {LAST_SUCCESS_MAX_HOURS} h)")

        since = fmt(now - timedelta(days=GAP_LOOKBACK_DAYS))
        gaps = con.execute(GAPS_SQL, (since, fmt(now), GAP_MAX_HOURS)).fetchall()
        report(f"no gaps between runs over {GAP_LOOKBACK_DAYS} days", not gaps,
               "; ".join(f"{a} -> {b} ({h} h)" for a, b, h in gaps) if gaps
               else f"none over {GAP_MAX_HOURS} h since {since}")
    finally:
        con.close()


def check_data(now: datetime, demand_lag: int) -> None:
    if not DB_PATH.is_file():
        report("data checks", False, f"no database at {DB_PATH.name}")
        return
    con = open_ro(DB_PATH)
    try:
        last = floor_hour(now - timedelta(hours=demand_lag))
        first = last - timedelta(hours=COMPLETENESS_HOURS - 1)
        missing = con.execute(DEMAND_COMPLETENESS_SQL, (fmt(first), fmt(last), "D", EXPECTED_REGIONS)).fetchall()
        report("demand complete for every hour (calendar)", not missing,
               (f"{len(missing)} hours with < {EXPECTED_REGIONS} regions: " + short_list(missing)) if missing
               else f"{EXPECTED_REGIONS} regions in all {COMPLETENESS_HOURS} hours {fmt(first)} .. {fmt(last)}")

        last = floor_hour(now - timedelta(hours=WEATHER_LAG_HOURS))
        first = last - timedelta(hours=COMPLETENESS_HOURS - 1)
        missing = con.execute(WEATHER_COMPLETENESS_SQL, (fmt(first), fmt(last), EXPECTED_LOCATIONS)).fetchall()
        report("weather complete for every hour (calendar)", not missing,
               (f"{len(missing)} hours with < {EXPECTED_LOCATIONS} locations: " + short_list(missing)) if missing
               else f"{EXPECTED_LOCATIONS} locations in all {COMPLETENESS_HOURS} hours {fmt(first)} .. {fmt(last)}")

        stale = []
        for name, latest in con.execute(DEMAND_LATEST_SQL, ("D",)):
            if latest is None or latest < fmt(now - timedelta(hours=DEMAND_FRESH_HOURS)):
                stale.append(f"{name} D {latest}")
        for name, latest in con.execute(WEATHER_LATEST_SQL):
            if latest is None or latest < fmt(now - timedelta(hours=WEATHER_FRESH_HOURS)):
                stale.append(f"{name} weather {latest}")
        report("every feed fresh relative to now", not stale,
               ", ".join(stale) if stale else f"D <= {DEMAND_FRESH_HOURS} h, weather <= {WEATHER_FRESH_HOURS} h old")
    finally:
        con.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Check the pipeline from outside: run log and data, read-only.")
    parser.add_argument("--now", help="check as of this time, e.g. 2026-11-20T09:30Z (default: now, UTC)")
    parser.add_argument("--demand-lag-hours", type=int, default=DEMAND_LAG_HOURS,
                        help=f"newest demand hours not yet expected (default {DEMAND_LAG_HOURS}); "
                             "a smaller value shows recent gaps in the missed-run drill")
    args = parser.parse_args()
    now = (datetime.strptime(args.now, TIME_FMT).replace(tzinfo=timezone.utc) if args.now
           else datetime.now(timezone.utc))

    print(f"monitor.py | now {fmt(now)}")
    check_run_log(now)
    check_data(now, args.demand_lag_hours)
    alarms = results.count("ALARM")
    print(f"\n{results.count('PASS')} PASS · {alarms} ALARM")
    return 1 if alarms else 0


if __name__ == "__main__":
    sys.exit(main())
