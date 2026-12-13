"""Measure the physical design of the serving layer (Milestone M6, docs/design.md section 4).

Run from the repository root, after a normal pipeline run:

    python src/measure.py

Read-only: data/grid.db is copied to a temporary file and every measurement (including index builds and
rebuilds of the serving layer) runs on the copy. The real database is hashed before and after.

Sections of the output, in the order of docs/design.md section 4:
  1  size and growth      rows and bytes per table, bytes per row, growth per year, full rebuild time
  2  questions and plans  Q1-Q5 on the serving layer: query plan and median time
  3  indexes              candidate indexes: plan, time, build time and size, without -> with
  4  views or tables      the same answer from the core tables (SQL + Python clock) vs the serving table
"""

import hashlib
import shutil
import sqlite3
import statistics
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
import build_serving  # noqa: E402  (same folder; only build() is used, on the copy)
from db import DB_PATH  # noqa: E402

REPEATS = 5  # each query runs once to warm the cache, then REPEATS times; the median is reported
CORE_TABLES = ["demand", "demand_clean", "weather", "weather_clean"]
SERVING_TABLES = ["fact_region_hour", "fact_region_day", "dim_date", "dim_region"]
# Fixed SQL text per table: no name is ever formatted into SQL.
COUNT_SQL = {
    "demand": "SELECT COUNT(*) FROM demand",
    "demand_clean": "SELECT COUNT(*) FROM demand_clean",
    "weather": "SELECT COUNT(*) FROM weather",
    "weather_clean": "SELECT COUNT(*) FROM weather_clean",
    "fact_region_hour": "SELECT COUNT(*) FROM fact_region_hour",
    "fact_region_day": "SELECT COUNT(*) FROM fact_region_day",
    "dim_date": "SELECT COUNT(*) FROM dim_date",
    "dim_region": "SELECT COUNT(*) FROM dim_region",
}
DROP_TABLE_SQL = {
    "demand": "DROP TABLE IF EXISTS demand",
    "demand_clean": "DROP TABLE IF EXISTS demand_clean",
    "weather": "DROP TABLE IF EXISTS weather",
    "weather_clean": "DROP TABLE IF EXISTS weather_clean",
    "fact_region_hour": "DROP TABLE IF EXISTS fact_region_hour",
    "fact_region_day": "DROP TABLE IF EXISTS fact_region_day",
    "dim_date": "DROP TABLE IF EXISTS dim_date",
    "dim_region": "DROP TABLE IF EXISTS dim_region",
}
DROP_INDEX_SQL = {
    "idx_hour_region_period": "DROP INDEX IF EXISTS idx_hour_region_period",
    "idx_day_region_date": "DROP INDEX IF EXISTS idx_day_region_date",
}
# New rows per day: 3 regions x 24 hours (x 2 series for demand)
ROWS_PER_DAY = {"demand": 144, "demand_clean": 144, "weather": 72, "weather_clean": 72,
                "fact_region_hour": 72, "fact_region_day": 3, "dim_date": 1, "dim_region": 0}

# The five questions of section 1, as they are asked against the serving layer.
QUESTIONS = {
    "Q1 peak local hour by month": """
        SELECT r.respondent, d.month, h.local_hour, AVG(h.demand_mwh) AS mean_mwh
        FROM fact_region_hour h
        JOIN dim_region r ON r.region_key = h.region_key
        JOIN dim_date d   ON d.date_key   = h.date_key
        WHERE h.demand_mwh IS NOT NULL
        GROUP BY r.respondent, d.month, h.local_hour""",
    "Q2 holiday vs same weekday": """
        WITH days AS (
            SELECT f.region_key, d.year, d.month, d.weekday, d.is_holiday,
                   f.demand_sum_mwh / f.demand_hours AS mean_mwh
            FROM fact_region_day f JOIN dim_date d ON d.date_key = f.date_key
            WHERE f.demand_hours >= 20 AND d.is_weekend = 0),
        normal AS (
            SELECT region_key, year, month, weekday, AVG(mean_mwh) AS mean_mwh
            FROM days WHERE is_holiday = 0 GROUP BY region_key, year, month, weekday)
        SELECT r.respondent, AVG(100.0 * (h.mean_mwh / n.mean_mwh - 1)) AS holiday_change_pct, COUNT(*) AS holidays
        FROM days h
        JOIN normal n ON n.region_key = h.region_key AND n.year = h.year AND n.month = h.month
                     AND n.weekday = h.weekday
        JOIN dim_region r ON r.region_key = h.region_key
        WHERE h.is_holiday = 1
        GROUP BY r.respondent""",
    "Q3 demand by temperature, 17:00 local": """
        SELECT r.respondent, CAST(h.temperature_c / 5 AS INTEGER) * 5 AS temp_bin_c,
               AVG(h.demand_mwh) AS mean_mwh, COUNT(*) AS hours
        FROM fact_region_hour h JOIN dim_region r ON r.region_key = h.region_key
        WHERE h.local_hour = 17 AND h.demand_mwh IS NOT NULL AND h.temperature_c IS NOT NULL
        GROUP BY r.respondent, temp_bin_c""",
    "Q4 MAPE, hot summer days vs other": """
        WITH summer AS (
            SELECT f.region_key, f.ape_sum, f.pair_hours,
                   NTILE(10) OVER (PARTITION BY f.region_key ORDER BY f.temp_max_c DESC) AS decile
            FROM fact_region_day f JOIN dim_date d ON d.date_key = f.date_key
            WHERE f.is_valid_day = 1 AND d.season = 'summer' AND f.temp_max_c IS NOT NULL)
        SELECT r.respondent,
               SUM(CASE WHEN decile = 1 THEN ape_sum END) / SUM(CASE WHEN decile = 1 THEN pair_hours END) AS mape_hot,
               SUM(CASE WHEN decile > 1 THEN ape_sum END) / SUM(CASE WHEN decile > 1 THEN pair_hours END) AS mape_other
        FROM summer s JOIN dim_region r ON r.region_key = s.region_key
        GROUP BY r.respondent""",
    "Q5 M7 training table": """
        SELECT r.respondent, d.local_date, d.weekday, d.is_holiday, d.is_working_day, d.season,
               f.demand_sum_mwh, f.demand_max_mwh, f.temp_sum_c / f.temp_hours AS temp_mean_c, f.temp_max_c,
               f.ape_sum / f.pair_hours AS eia_mape
        FROM fact_region_day f
        JOIN dim_region r ON r.region_key = f.region_key
        JOIN dim_date d   ON d.date_key   = f.date_key
        WHERE f.is_valid_day = 1 AND f.temp_hours > 0
        ORDER BY r.respondent, d.local_date""",
}

# Candidate indexes, each with the query it is for. The region and the window are filled in from the data.
INDEXES = [
    ("idx_hour_region_period", "CREATE INDEX idx_hour_region_period ON fact_region_hour (region_key, period_utc)",
     "P1 one region, last 7 days, hourly (dashboard)", """
        SELECT period_utc, local_hour, demand_mwh, forecast_mwh, temperature_c
        FROM fact_region_hour
        WHERE region_key = :region AND period_utc >= :since_hour
        ORDER BY period_utc"""),
    ("idx_hour_region_period", None,
     "V1 validate.py: each region-hour once", """
        SELECT COUNT(*) FROM (SELECT region_key, period_utc FROM fact_region_hour
                              GROUP BY region_key, period_utc HAVING COUNT(*) > 1)"""),
    ("idx_day_region_date", "CREATE INDEX idx_day_region_date ON fact_region_day (region_key, date_key)",
     "P2 one region, daily MAPE, last 90 days (monitoring)", """
        SELECT date_key, ape_sum / pair_hours AS mape, is_valid_day
        FROM fact_region_day
        WHERE region_key = :region AND date_key >= :since_day
        ORDER BY date_key"""),
]

# Views-or-tables comparison: daily MAPE per region from demand_clean, with the clock applied in Python,
# as a view could not (SQL has no time zone rules). Same pivot as core_mape_region in validate.py.
CORE_Q4_SQL = """
SELECT r.respondent, p.period_utc, p.actual, p.forecast
FROM (SELECT d.region_key, d.period_utc,
             MAX(CASE WHEN m.role = 'actual'   THEN d.value_mwh END) AS actual,
             MAX(CASE WHEN m.role = 'forecast' THEN d.value_mwh END) AS forecast
      FROM demand_clean d JOIN map_series_type m ON m.type_key = d.type_key
      GROUP BY d.region_key, d.period_utc) p
JOIN region r ON r.region_key = p.region_key
WHERE p.actual > 0 AND p.forecast IS NOT NULL
"""
SERVING_Q4_DAILY_SQL = """
SELECT r.respondent, f.date_key, f.ape_sum / f.pair_hours
FROM fact_region_day f JOIN dim_region r ON r.region_key = f.region_key
WHERE f.is_valid_day = 1
"""


def file_hash(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def mb(n_bytes) -> str:
    return f"{n_bytes / 1_000_000:.1f} MB"


def median_ms(con, sql, params=None, repeats=REPEATS):
    """Run once to warm up, then `repeats` times; return (median ms, rows returned)."""
    params = params or {}
    rows = con.execute(sql, params).fetchall()
    times = []
    for _ in range(repeats):
        start = time.perf_counter()
        rows = con.execute(sql, params).fetchall()
        times.append((time.perf_counter() - start) * 1000)
    return statistics.median(times), len(rows)


def plan(con, sql, params=None) -> str:
    """EXPLAIN QUERY PLAN as one line: the detail of every step, joined with ' | '."""
    steps = con.execute("EXPLAIN QUERY PLAN " + sql, params or {}).fetchall()
    return " | ".join(step[-1] for step in steps)


def table_bytes(con, db_file: Path, names) -> dict:
    """Bytes per table including its indexes. dbstat when SQLite has it; otherwise drop-and-vacuum on a copy."""
    try:
        rows = con.execute("""SELECT m.tbl_name, SUM(s.pgsize) FROM dbstat s
                              JOIN sqlite_master m ON m.name = s.name GROUP BY m.tbl_name""").fetchall()
        sizes = dict(rows)
        return {n: sizes.get(n, 0) for n in names}
    except sqlite3.OperationalError:  # dbstat not compiled into this SQLite
        pass
    sizes = {}
    scratch = db_file.with_suffix(".size.db")
    shutil.copyfile(db_file, scratch)
    tmp = sqlite3.connect(scratch)
    try:
        tmp.execute("VACUUM")
        before = scratch.stat().st_size
        for n in names:
            tmp.execute(DROP_TABLE_SQL[n])
            tmp.commit()
            tmp.execute("VACUUM")
            after = scratch.stat().st_size
            sizes[n], before = before - after, after
    finally:
        tmp.close()
        scratch.unlink()
    return sizes


def db_size(con) -> int:
    return con.execute("PRAGMA page_count").fetchone()[0] * con.execute("PRAGMA page_size").fetchone()[0]


def timed_build(con):
    """Rebuild the serving layer on the copy with build_serving.build(); return seconds."""
    con.isolation_level = None
    start = time.perf_counter()
    build_serving.build(con)
    seconds = time.perf_counter() - start
    con.isolation_level = ""
    return seconds


def section_size(con, copy_path):
    print("\n== 1. Size and growth ==")
    print(f"database file (copy, after VACUUM): {mb(db_size(con))}")
    sizes = table_bytes(con, copy_path, CORE_TABLES + SERVING_TABLES)
    print(f"{'table':<18}{'rows':>12}{'size':>12}{'bytes/row':>11}{'rows/day':>10}{'growth/year':>13}")
    serving_year = 0
    for name in CORE_TABLES + SERVING_TABLES:
        rows = con.execute(COUNT_SQL[name]).fetchone()[0]
        per_row = sizes[name] / rows if rows else 0
        per_year = per_row * ROWS_PER_DAY[name] * 365
        if name in SERVING_TABLES:
            serving_year += per_year
        print(f"{name:<18}{rows:>12,}{mb(sizes[name]):>12}{per_row:>11.0f}{ROWS_PER_DAY[name]:>10}{mb(per_year):>13}")
    core = sum(sizes[n] for n in CORE_TABLES)
    serving = sum(sizes[n] for n in SERVING_TABLES)
    print(f"serving layer {mb(serving)} = {serving / core:.0%} of the core tables ({mb(core)}); "
          f"grows about {mb(serving_year)} per year")
    first, last = con.execute("SELECT MIN(local_date), MAX(local_date) FROM dim_date").fetchone()
    print(f"dates covered: {first} .. {last}")
    seconds = [timed_build(con) for _ in range(3)]
    print(f"full rebuild (build_serving.build, 3 runs): median {statistics.median(seconds):.1f} s "
          f"(min {min(seconds):.1f}, max {max(seconds):.1f})")
    return statistics.median(seconds)


def section_questions(con):
    print("\n== 2. Questions and plans (serving layer, no extra indexes) ==")
    for name, sql in QUESTIONS.items():
        ms, n = median_ms(con, sql)
        print(f"{name}: {ms:.1f} ms, {n:,} rows")
        print(f"    plan: {plan(con, sql)}")


def section_indexes(con, rebuild_s):
    print("\n== 3. Indexes (each measured without, then with) ==")
    region = con.execute("SELECT region_key FROM dim_region WHERE respondent = 'CISO'").fetchone()
    region = region[0] if region else con.execute("SELECT MIN(region_key) FROM dim_region").fetchone()[0]
    last_hour = con.execute("SELECT MAX(period_utc) FROM fact_region_hour").fetchone()[0]
    since_hour = (datetime.strptime(last_hour, "%Y-%m-%dT%H:%MZ") - timedelta(days=7)).strftime("%Y-%m-%dT%H:%MZ")
    since_day = con.execute("SELECT MIN(date_key) FROM (SELECT date_key FROM dim_date "
                            "ORDER BY date_key DESC LIMIT 90)").fetchone()[0]
    params = {"region": region, "since_hour": since_hour, "since_day": since_day}
    print(f"parameters: region_key {region}, since {since_hour} (P1), since {since_day} (P2)")

    before = {}
    for _, _, label, sql in INDEXES:
        before[label] = (plan(con, sql, params), *median_ms(con, sql, params))

    size_without = db_size(con)
    built = {}
    for index, create, _, _ in INDEXES:
        if create is None or index in built:
            continue
        start = time.perf_counter()
        con.execute(create)
        con.commit()
        seconds = time.perf_counter() - start
        size = db_size(con)
        built[index] = (seconds, size - size_without)
        size_without = size

    for index, _, label, sql in INDEXES:
        plan_b, ms_b, n = before[label]
        plan_a, ms_a, _ = (plan(con, sql, params), *median_ms(con, sql, params))
        seconds, grown = built[index]
        print(f"{label}  [{index}]  ({n:,} rows)")
        print(f"    plan before: {plan_b}")
        print(f"    plan after:  {plan_a}")
        print(f"    time: {ms_b:.2f} ms -> {ms_a:.2f} ms")
        print(f"    index build: {seconds * 1000:.0f} ms, +{mb(grown)} "
              f"(serving rebuild {rebuild_s:.1f} s -> {rebuild_s + seconds:.1f} s)")

    print("questions Q1-Q5 with both indexes (a full scan must not get slower):")
    for name, sql in QUESTIONS.items():
        ms, _ = median_ms(con, sql)
        print(f"    {name}: {ms:.1f} ms")
    for index, create, _, _ in INDEXES:
        if create is not None:
            con.execute(DROP_INDEX_SQL[index])
    con.commit()


def core_q4_daily(con):
    """Daily MAPE per region from the core tables: the clock and the coverage rule in Python."""
    tz = {code: ZoneInfo(name) for code, name in build_serving.REGION_TZ.items()}
    days = {}
    for respondent, period, actual, forecast in con.execute(CORE_Q4_SQL):
        utc = datetime.strptime(period, "%Y-%m-%dT%H:%MZ").replace(tzinfo=timezone.utc)
        key = (respondent, utc.astimezone(tz[respondent]).date())
        total, hours = days.get(key, (0.0, 0))
        days[key] = (total + abs(forecast - actual) / actual * 100, hours + 1)
    return [(r, d, s / h) for (r, d), (s, h) in days.items() if h >= build_serving.DAILY_MIN_HOURS]


def section_views(con, rebuild_s):
    print("\n== 4. Views or tables: daily MAPE per region (Q4's first step), valid days only ==")
    times, rows = [], []
    core_q4_daily(con)
    for _ in range(3):
        start = time.perf_counter()
        rows = core_q4_daily(con)
        times.append((time.perf_counter() - start) * 1000)
    core_ms = statistics.median(times)
    serving_ms, serving_rows = median_ms(con, SERVING_Q4_DAILY_SQL)
    print(f"core tables + Python clock (what a view would have to do each time): {core_ms:,.0f} ms, {len(rows):,} days")
    print(f"serving table fact_region_day:                                    {serving_ms:,.1f} ms, "
          f"{serving_rows:,} days")
    print(f"the table answers {core_ms / serving_ms:,.0f}x faster; it costs one rebuild of {rebuild_s:.1f} s per "
          f"hourly run")


def main() -> int:
    if not DB_PATH.is_file():
        print(f"database not found: {DB_PATH} (run the pipeline first)", file=sys.stderr)
        return 1
    print(f"measure.py · {datetime.now(timezone.utc):%Y-%m-%dT%H:%MZ} · SQLite {sqlite3.sqlite_version} · "
          f"Python {sys.version.split()[0]} · {sys.platform}")
    hash_before = file_hash(DB_PATH)

    with tempfile.TemporaryDirectory() as tmp:
        copy_path = Path(tmp) / "grid_copy.db"
        source = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
        con = sqlite3.connect(copy_path)
        source.backup(con)
        source.close()
        con.execute("VACUUM")  # same starting point on every machine: no free pages
        missing = [t for t in SERVING_TABLES
                   if not con.execute("SELECT 1 FROM sqlite_master WHERE name = ?", (t,)).fetchone()]
        if missing:
            print(f"serving tables missing: {missing} (run python src/build_serving.py first)", file=sys.stderr)
            con.close()
            return 1
        try:
            rebuild_s = section_size(con, copy_path)
            section_questions(con)
            section_indexes(con, rebuild_s)
            section_views(con, rebuild_s)
        finally:
            con.close()

    unchanged = file_hash(DB_PATH) == hash_before
    print(f"\ndata/grid.db unchanged: {'OK' if unchanged else 'CHANGED'} (hashed before and after)")
    return 0 if unchanged else 1


if __name__ == "__main__":
    sys.exit(main())