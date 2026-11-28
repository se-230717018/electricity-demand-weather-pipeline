"""Drill helper (M5, "a step that fails"): plant or remove a database fault that makes clean.py fail.

    python ops/drill_step_fail.py on    # every insert into demand_clean now aborts -> clean.py exits 1
    python ops/drill_step_fail.py off   # remove the fault again (always run this after the drill)

The fault is a trigger in data/grid.db; clean.py rolls back, so the cleaned layer stays as it was.
"""
import sqlite3
import sys
from pathlib import Path

DB = Path(__file__).resolve().parent.parent / "data" / "grid.db"
ON_SQL = ("CREATE TRIGGER IF NOT EXISTS drill_fail BEFORE INSERT ON demand_clean "
          "BEGIN SELECT RAISE(ABORT, 'drill: injected failure'); END")
OFF_SQL = "DROP TRIGGER IF EXISTS drill_fail"

if len(sys.argv) != 2 or sys.argv[1] not in ("on", "off"):
    sys.exit("usage: python ops/drill_step_fail.py on|off")
if not DB.is_file():
    sys.exit(f"database not found: {DB}")
con = sqlite3.connect(DB)
with con:
    con.execute(ON_SQL if sys.argv[1] == "on" else OFF_SQL)
con.close()
print(f"drill fault {sys.argv[1]}")
