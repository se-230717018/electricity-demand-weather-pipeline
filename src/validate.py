"""Data-quality expectations as code (Milestone M3).

Checks the cleaned layer and prints one line per check: PASS, WARN or STOP.
Exits with status 1 if any STOP check fails; WARNs are printed every run but
do not stop the pipeline. Run from the repository root after clean.py:

    python src/validate.py                                  # checks data/grid.db, run time = now
    python src/validate.py --run-time 2026-11-20T08:10Z     # the pipeline's clock (run_pipeline.py passes it)
    python src/validate.py <db_path>                        # checks another copy (used by validate_selftest.py)

M6: STOP checks that the serving layer agrees with the core (reconciliation, each record once, no fact
without its dimension row, additive parts agree) and a coverage WARN.
M5: freshness is measured from the run time, not from the newest row; a volume check compares the rows
delivered by the newest retrieval with earlier runs (history kept in data/pipeline_log.db).
"""

import argparse
import sqlite3
import statistics
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import clean_config as cfg
from db import DB_PATH, ROOT, connect

LOG_DB = ROOT / "data" / "pipeline_log.db"

# Thresholds (M5). Each value and its reason; see docs/pipeline.md.
DEMAND_FRESH_HOURS = 24     # EIA publishes actual demand within a few hours; a day without it means the feed stopped
WEATHER_FRESH_HOURS = 72    # ingest asks Open-Meteo only up to the day before the run time, so 24-48 h is normal
ENTITY_LAG_HOURS = 6        # one region (or location) this far behind the newest one has gone quiet on its own
DF_RECENT_DAYS = (7, 2)     # DF-vs-D compared only from 7 to 2 days before the run time: older gaps are known (M3)
KNOWN_FORECAST_MISMATCH = 1 # CISO 2025-07-31T21Z, documented in M3/M4; WARN only if a new one appears
VOLUME_HISTORY_RUNS = 48    # compare with the median of the last 48 recorded runs (about two days)
VOLUME_FACTOR = 10          # ten times the usual volume is a WARN, as is zero
TIME_FMT = "%Y-%m-%dT%H:%MZ"
INVALID_DAY_WARN_SHARE = 0.02  # M6: more than 2% of region-days failing the coverage rule is unusual (now well below)
AGREE_TOLERANCE = 1e-9        # M6: relative difference allowed between serving and core means (float rounding)

# Flags whose cleaned value must be NULL (untrusted). Same lists as sql/clean_schema.sql.
DEMAND_NULL_FLAGS = ("missing_not_reported", "invalid_nonpositive", "invalid_dropout", "stuck_value")

# Every value below reaches SQL through a placeholder; the SQL text itself is fixed.
SQL = {
    "demand_rows": "SELECT COUNT(*) FROM demand",
    "demand_clean_rows": "SELECT COUNT(*) FROM demand_clean",
    "weather_rows": "SELECT COUNT(*) FROM weather",
    "weather_clean_rows": "SELECT COUNT(*) FROM weather_clean",
    "demand_nonpositive": "SELECT COUNT(*) FROM demand_clean WHERE value_mwh <= 0",
    "demand_untrusted_kept": "SELECT COUNT(*) FROM demand_clean "
                             "WHERE value_mwh_flag IN (?, ?, ?, ?) AND value_mwh IS NOT NULL",
    "temp_out": "SELECT COUNT(*) FROM weather_clean WHERE temperature_c < ? OR temperature_c > ?",
    "humidity_out": "SELECT COUNT(*) FROM weather_clean "
                    "WHERE relative_humidity_pct < ? OR relative_humidity_pct > ?",
    "precip_out": "SELECT COUNT(*) FROM weather_clean WHERE precipitation_mm < ?",
    "null_share": """
        SELECT r.respondent || ' ' || s.type_code, COUNT(*), SUM(d.value_mwh IS NULL)
        FROM demand_clean d
        JOIN region r ON r.region_key = d.region_key
        JOIN series_type s ON s.type_key = d.type_key
        GROUP BY 1 ORDER BY 1""",
    "latest_weather": """
        SELECT l.location_code, MAX(w.observed_at)
        FROM weather_clean w JOIN location l ON l.location_key = w.location_key
        WHERE w.temperature_c IS NOT NULL
        GROUP BY l.location_code ORDER BY 1""",
    "df_vs_d_hours": """
        SELECT r.respondent,
               SUM(m.role = 'actual'), SUM(m.role = 'forecast')
        FROM demand_clean d
        JOIN region r ON r.region_key = d.region_key
        JOIN map_series_type m ON m.type_key = d.type_key
        GROUP BY r.respondent ORDER BY 1""",
    "flag_count": "SELECT COUNT(*) FROM demand_clean WHERE value_mwh_flag = ?",
    "latest_actual_demand": """
        SELECT r.respondent, MAX(d.period_utc)
        FROM demand_clean d
        JOIN region r ON r.region_key = d.region_key
        JOIN map_series_type m ON m.type_key = d.type_key
        WHERE m.role = 'actual' AND d.value_mwh IS NOT NULL
        GROUP BY r.respondent ORDER BY 1""",
    "df_missing_recent": """
        SELECT r.respondent, COUNT(*)
        FROM demand_clean a
        JOIN region r ON r.region_key = a.region_key
        JOIN map_series_type ma ON ma.type_key = a.type_key AND ma.role = 'actual'
        WHERE a.period_utc >= ? AND a.period_utc < ?
          AND NOT EXISTS (
              SELECT 1 FROM demand_clean f
              JOIN map_series_type mf ON mf.type_key = f.type_key AND mf.role = 'forecast'
              WHERE f.region_key = a.region_key AND f.period_utc = a.period_utc)
        GROUP BY r.respondent ORDER BY 1""",
    # M6 serving-layer checks
    "serving_tables": """
        SELECT COUNT(*) FROM sqlite_master
        WHERE type = 'table' AND name IN ('dim_region', 'dim_date', 'fact_region_hour', 'fact_region_day')""",
    "serving_reconcile": """
        SELECT (SELECT COALESCE(SUM(has_actual), 0) FROM fact_region_hour),
               (SELECT COUNT(*) FROM demand_clean d JOIN map_series_type m ON m.type_key = d.type_key
                WHERE m.role = 'actual'),
               (SELECT COALESCE(SUM(has_forecast), 0) FROM fact_region_hour),
               (SELECT COUNT(*) FROM demand_clean d JOIN map_series_type m ON m.type_key = d.type_key
                WHERE m.role = 'forecast')""",
    "serving_duplicates": """
        SELECT COUNT(*) FROM (SELECT region_key, period_utc FROM fact_region_hour
                              GROUP BY region_key, period_utc HAVING COUNT(*) > 1)""",
    "serving_day_hours": """
        SELECT (SELECT COALESCE(SUM(hours_present), 0) FROM fact_region_day),
               (SELECT COUNT(*) FROM fact_region_hour)""",
    "serving_orphans": """
        SELECT (SELECT COUNT(*) FROM fact_region_hour f
                WHERE NOT EXISTS (SELECT 1 FROM dim_date d WHERE d.date_key = f.date_key)
                   OR NOT EXISTS (SELECT 1 FROM dim_region r WHERE r.region_key = f.region_key)),
               (SELECT COUNT(*) FROM fact_region_day f
                WHERE NOT EXISTS (SELECT 1 FROM dim_date d WHERE d.date_key = f.date_key)
                   OR NOT EXISTS (SELECT 1 FROM dim_region r WHERE r.region_key = f.region_key))""",
    "serving_mape_region": """
        SELECT r.region_key, r.respondent, SUM(f.ape_sum) / SUM(f.pair_hours)
        FROM fact_region_day f JOIN dim_region r ON r.region_key = f.region_key
        WHERE r.region_key = (SELECT MIN(region_key) FROM dim_region)""",
    "core_mape_region": """
        SELECT AVG(ABS(fc - ac) / ac * 100) FROM (
            SELECT MAX(CASE WHEN m.role = 'actual' THEN d.value_mwh END) AS ac,
                   MAX(CASE WHEN m.role = 'forecast' THEN d.value_mwh END) AS fc
            FROM demand_clean d JOIN map_series_type m ON m.type_key = d.type_key
            WHERE d.region_key = ?
            GROUP BY d.period_utc)
        WHERE ac > 0 AND fc IS NOT NULL""",
    "serving_invalid_days": "SELECT COUNT(*), COALESCE(SUM(is_valid_day = 0), 0) FROM fact_region_day",
    "newest_batch_demand": "SELECT COUNT(*) FROM demand WHERE retrieved_at = (SELECT MAX(retrieved_at) FROM demand)",
    "newest_batch_weather": "SELECT COUNT(*) FROM weather WHERE retrieved_at = (SELECT MAX(retrieved_at) FROM weather)",
    "unmapped_locations": "SELECT COUNT(*) FROM location WHERE location_key NOT IN "
                          "(SELECT location_key FROM map_region_location)",
    "unmapped_types": "SELECT COUNT(*) FROM series_type WHERE type_key NOT IN "
                      "(SELECT type_key FROM map_series_type)",
}

results = []


def check(level_if_bad, name, ok, detail):
    status = "PASS" if ok else level_if_bad
    results.append(status)
    print(f"{status:<4}  {name:<52} {detail}")


def fmt(t: datetime) -> str:
    return t.strftime(TIME_FMT)


def parse(text: str) -> datetime:
    return datetime.strptime(text, TIME_FMT).replace(tzinfo=timezone.utc)


VOLUME_SCHEMA = """
CREATE TABLE IF NOT EXISTS validate_volume (
    run_time TEXT NOT NULL,
    source   TEXT NOT NULL,
    rows     INTEGER NOT NULL,
    PRIMARY KEY (run_time, source)
) STRICT
"""


def typical_volume(source: str, run_time: datetime):
    """Median rows of the newest retrieval over earlier runs; None without history."""
    if not LOG_DB.is_file():
        return None
    con = sqlite3.connect(LOG_DB)
    try:
        con.execute(VOLUME_SCHEMA)
        rows = [r for (r,) in con.execute(
            "SELECT rows FROM validate_volume WHERE source = ? AND run_time < ? ORDER BY run_time DESC LIMIT ?",
            (source, fmt(run_time), VOLUME_HISTORY_RUNS))]
    finally:
        con.close()
    return statistics.median(rows) if rows else None


def save_volume(source: str, run_time: datetime, rows: int) -> None:
    con = sqlite3.connect(LOG_DB)
    try:
        con.execute(VOLUME_SCHEMA)
        with con:
            con.execute("INSERT OR REPLACE INTO validate_volume (run_time, source, rows) VALUES (?, ?, ?)",
                        (fmt(run_time), source, rows))
    finally:
        con.close()


def one(con, key, params=()):
    return con.execute(SQL[key], params).fetchone()[0]


def run_checks(db_path=DB_PATH, run_time=None, record_volume=False):
    run_time = run_time or datetime.now(timezone.utc)
    con = connect(db_path)
    try:
        # STOP 1-2: same row count as the raw tables (flag, don't delete).
        for table in ("demand", "weather"):
            raw, clean = one(con, f"{table}_rows"), one(con, f"{table}_clean_rows")
            check("STOP", f"{table}_clean row count equals {table}", raw == clean, f"{clean:,} = {raw:,}"
                  if raw == clean else f"{clean:,} != {raw:,}")

        # STOP 3: no impossible value survives in a cleaned column (family 2 rules).
        bad_demand = one(con, "demand_nonpositive")
        check("STOP", "no cleaned demand value <= 0 MWh", bad_demand == 0, f"{bad_demand} found")
        limits = ("TEMP_MIN_C", "TEMP_MAX_C", "HUMIDITY_MIN_PCT", "HUMIDITY_MAX_PCT", "PRECIP_MIN_MM")
        missing = [name for name in limits if not hasattr(cfg, name)]
        if missing:
            check("STOP", "no cleaned weather value outside its valid range", False,
                  "constants missing in clean_config.py: " + ", ".join(missing))
        else:
            bad_weather = (one(con, "temp_out", (cfg.TEMP_MIN_C, cfg.TEMP_MAX_C))
                           + one(con, "humidity_out", (cfg.HUMIDITY_MIN_PCT, cfg.HUMIDITY_MAX_PCT))
                           + one(con, "precip_out", (cfg.PRECIP_MIN_MM,)))
            check("STOP", "no cleaned weather value outside its valid range", bad_weather == 0,
                  f"{bad_weather} found (temp {cfg.TEMP_MIN_C}..{cfg.TEMP_MAX_C} C, "
                  f"humidity {cfg.HUMIDITY_MIN_PCT}..{cfg.HUMIDITY_MAX_PCT} %, precip >= {cfg.PRECIP_MIN_MM} mm)")

        # STOP 4: an untrusted flag always comes with a NULL cleaned value.
        kept = one(con, "demand_untrusted_kept", DEMAND_NULL_FLAGS)
        check("STOP", "untrusted demand flags carry a NULL cleaned value", kept == 0, f"{kept} rows break this")

        # STOP 5: every reference resolves.
        problems = con.execute("PRAGMA foreign_key_check").fetchall()
        check("STOP", "foreign_key_check", not problems, "OK" if not problems else f"{len(problems)} problems")

        # STOP 6: every location and series type has a mapping decision.
        unmapped = one(con, "unmapped_locations") + one(con, "unmapped_types")
        check("STOP", "every location and series type is mapped", unmapped == 0, f"{unmapped} unmapped")

        # WARN 7: missing share per region x series below the chosen threshold.
        over = []
        for entity, total, nulls in con.execute(SQL["null_share"]):
            if total and nulls / total > cfg.WARN_NULL_SHARE:
                over.append(f"{entity} {nulls / total:.2%}")
        check("WARN", f"NULL share at most {cfg.WARN_NULL_SHARE:.0%} per region x series", not over,
              ", ".join(over) if over else "all within")

        # WARN 8 (M5): freshness from the run time - the whole feed stopping shows up here.
        stale = []
        for name, latest in con.execute(SQL["latest_actual_demand"]):
            if latest < fmt(run_time - timedelta(hours=DEMAND_FRESH_HOURS)):
                stale.append(f"{name} D {latest}")
        for name, latest in con.execute(SQL["latest_weather"]):
            if latest < fmt(run_time - timedelta(hours=WEATHER_FRESH_HOURS)):
                stale.append(f"{name} weather {latest}")
        check("WARN", "every feed is fresh relative to the run time", not stale,
              (", ".join(stale) if stale else "all fresh")
              + f" (run time {fmt(run_time)}; D <= {DEMAND_FRESH_HOURS} h, weather <= {WEATHER_FRESH_HOURS} h old)")

        # WARN 9: per entity - one region or location going quiet while the others continue.
        behind = []
        for key in ("latest_actual_demand", "latest_weather"):
            latest = con.execute(SQL[key]).fetchall()
            newest = max((t for _, t in latest), default=None)
            for name, t in latest:
                if parse(t) < parse(newest) - timedelta(hours=ENTITY_LAG_HOURS):
                    behind.append(f"{name} {t} (newest {newest})")
        check("WARN", f"no region or location over {ENTITY_LAG_HOURS} h behind the others", not behind,
              ", ".join(behind) if behind else "all within")

        # WARN 10 (data-specific): DF covers every recent hour that D covers. Older gaps are known (M3 report);
        # comparing the whole history made this a permanent WARN, so it now looks at recent days only.
        lo, hi = (fmt(run_time - timedelta(days=d)) for d in DF_RECENT_DAYS)
        gaps = [f"{r} {n}" for r, n in con.execute(SQL["df_missing_recent"], (lo, hi))]
        check("WARN", "DF covers every D hour in recent days", not gaps,
              (f"hours missing in DF ({lo} .. {hi}): " + ", ".join(gaps)) if gaps else f"equal ({lo} .. {hi})")

        # WARN 11 (data-specific): no new stuck values or forecast mismatches beyond the documented ones.
        for flag, known in (("stuck_value", 0), ("forecast_mismatch", KNOWN_FORECAST_MISMATCH)):
            n = one(con, "flag_count", (flag,))
            check("WARN", f"no new {flag} flags in demand_clean", n <= known,
                  f"{n} rows ({known} known and documented)")

        # M6: serving layer (built by build_serving.py). STOP checks unless stated.
        if one(con, "serving_tables") < 4:
            check("STOP", "serving layer exists", False, "dim_region, dim_date, fact_region_hour, fact_region_day missing")
        else:
            got_d, want_d, got_f, want_f = con.execute(SQL["serving_reconcile"]).fetchone()
            check("STOP", "serving: every cleaned D and DF row accounted for", got_d == want_d and got_f == want_f,
                  f"D {got_d:,} = {want_d:,}; DF {got_f:,} = {want_f:,}")
            dups = one(con, "serving_duplicates")
            day_hours, hour_rows = con.execute(SQL["serving_day_hours"]).fetchone()
            check("STOP", "serving: each region-hour exactly once", dups == 0 and day_hours == hour_rows,
                  f"{dups} duplicated region-hours; day table holds {day_hours:,} of {hour_rows:,} hours")
            orphan_h, orphan_d = con.execute(SQL["serving_orphans"]).fetchone()
            check("STOP", "serving: no fact without its date and region", orphan_h == 0 and orphan_d == 0,
                  f"{orphan_h} hourly and {orphan_d} daily rows without a dim_date / dim_region row")
            region_key, name, served = con.execute(SQL["serving_mape_region"]).fetchone()
            core = one(con, "core_mape_region", (region_key,))
            agree = served is not None and core is not None and abs(served - core) <= AGREE_TOLERANCE * abs(core)
            check("STOP", "serving: additive parts agree with the core (MAPE)", agree,
                  f"{name}: SUM(ape_sum)/SUM(pair_hours) {served if served is None else round(served, 6)} "
                  f"vs core {core if core is None else round(core, 6)}")
            days, invalid = con.execute(SQL["serving_invalid_days"]).fetchone()
            share = invalid / days if days else 0
            check("WARN", f"serving: at most {INVALID_DAY_WARN_SHARE:.0%} of region-days fail coverage",
                  share <= INVALID_DAY_WARN_SHARE, f"{invalid:,} of {days:,} region-days not valid ({share:.2%})")

        # WARN 12 (M5): volume - rows delivered by the newest retrieval, compared with earlier runs.
        volumes = {"demand": one(con, "newest_batch_demand"), "weather": one(con, "newest_batch_weather")}
        odd = []
        for source, rows in volumes.items():
            usual = typical_volume(source, run_time) if record_volume else None
            if rows == 0 or (usual and rows > VOLUME_FACTOR * usual):
                odd.append(f"{source} {rows:,} (usual {usual:,.0f})" if usual else f"{source} {rows:,}")
            if record_volume:
                save_volume(source, run_time, rows)
        check("WARN", "newest retrieval has a usual number of rows", not odd,
              ", ".join(odd) if odd else ", ".join(f"{k} {v:,}" for k, v in volumes.items()))
    finally:
        con.close()
    return "STOP" not in results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Data-quality checks on the cleaned layer.")
    parser.add_argument("db", nargs="?", type=Path, default=DB_PATH, help="database to check (default: data/grid.db)")
    parser.add_argument("--run-time", help="pipeline clock, e.g. 2026-11-20T08:10Z (default: now, UTC)")
    args = parser.parse_args()
    clock = parse(args.run_time) if args.run_time else datetime.now(timezone.utc)
    # Volume history is recorded only for the real database, never for test copies.
    ok = run_checks(args.db, clock, record_volume=args.db.resolve() == DB_PATH.resolve())
    stops, warns = results.count("STOP"), results.count("WARN")
    print(f"\n{results.count('PASS')} PASS · {warns} WARN · {stops} STOP")
    sys.exit(0 if ok else 1)
