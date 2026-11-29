"""Summarise the run log for docs/pipeline.md (M5 evidence): one query, its output.

    python ops/run_log_summary.py

Scheduled runs start at minute 26 (ops/task_scheduler.xml); other run times are runs by hand (drills, tests).
"""
import sqlite3
from pathlib import Path

LOG_DB = Path(__file__).resolve().parent.parent / "data" / "pipeline_log.db"

SUMMARY_SQL = """
SELECT MIN(run_time), MAX(run_time),
       COUNT(*)                                        AS runs,
       SUM(substr(run_time, 15, 2) = '26')             AS scheduled_runs,
       COUNT(DISTINCT substr(run_time, 1, 10))         AS days,
       SUM(failed)                                     AS failed_runs
FROM (SELECT run_id, MIN(run_time) AS run_time, MAX(exit_code <> 0) AS failed
      FROM pipeline_run GROUP BY run_id)
"""
PER_DAY_SQL = """
SELECT substr(run_time, 1, 10) AS day, COUNT(*) AS runs, SUM(failed) AS failed
FROM (SELECT run_id, MIN(run_time) AS run_time, MAX(exit_code <> 0) AS failed
      FROM pipeline_run WHERE substr(run_time, 15, 2) = '26' GROUP BY run_id)
GROUP BY day ORDER BY day
"""
FAILURES_SQL = """
SELECT run_time, step, exit_code, detail FROM pipeline_run WHERE exit_code <> 0 ORDER BY run_time, step
"""

con = sqlite3.connect(LOG_DB.as_uri() + "?mode=ro", uri=True)
first, last, runs, scheduled, days, failed = con.execute(SUMMARY_SQL).fetchone()
print(f"first run {first} | last run {last} | runs {runs} (scheduled {scheduled}) | days {days} | failed runs {failed}")
print("\nscheduled runs per day (UTC):")
for day, n, f in con.execute(PER_DAY_SQL):
    print(f"  {day}  {n:>3} runs  {f} failed")
print("\nfailed steps:")
for run_time, step, code, detail in con.execute(FAILURES_SQL):
    print(f"  {run_time}  {step:<16} exit {code:<4} {detail}")
con.close()
