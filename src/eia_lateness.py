"""How late EIA data arrives, and whether old values change later.

Reads only the landed raw files in data/raw/eia/ (no API calls, no database:
the demand table keeps just the newest version of each hour, the raw files
keep every version we ever retrieved).

Run from the repository root:
    python src/eia_lateness.py                 # runs since 2026-11-28 (incremental runs)
    python src/eia_lateness.py --since 2026-11-28
"""

import argparse
import json
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

RAW_EIA = Path(__file__).resolve().parent.parent / "data" / "raw" / "eia"


def parse_run_ts(name: str) -> datetime:
    """'20261128T171241Z_NYIS_page001.json' -> UTC datetime of the retrieval."""
    return datetime.strptime(name.split("_")[0], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)


def parse_period(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%dT%H").replace(tzinfo=timezone.utc)


def load_runs(since: datetime):
    """{run_ts: {(respondent, type, period): value}} for runs retrieved on/after `since`."""
    runs = defaultdict(dict)
    for path in sorted(RAW_EIA.glob("*.json")):
        run_ts = parse_run_ts(path.name)
        if run_ts < since:
            continue
        rows = json.loads(path.read_text(encoding="utf-8")).get("response", {}).get("data") or []
        for r in rows:
            if r.get("respondent") and r.get("type") and r.get("period"):
                runs[run_ts][(r["respondent"], r["type"], r["period"])] = r.get("value")
    return dict(sorted(runs.items()))


def lateness(runs):
    """Per region x series: hours between retrieval and the newest hour that has a value."""
    lags = defaultdict(list)
    for run_ts, values in runs.items():
        newest = {}
        for (resp, typ, period), value in values.items():
            if value is None:
                continue
            key = (resp, typ)
            if key not in newest or period > newest[key]:
                newest[key] = period
        for key, period in newest.items():
            lags[key].append((run_ts - parse_period(period)).total_seconds() / 3600)
    return lags


def revisions(runs):
    """Values that differ between two runs for the same hour, and how old the hour was."""
    history = defaultdict(list)  # (resp, type, period) -> [(run_ts, value), ...]
    for run_ts, values in runs.items():
        for key, value in values.items():
            history[key].append((run_ts, value))

    changed = defaultdict(list)  # (resp, type) -> [age_hours, ...]
    filled = defaultdict(int)    # (resp, type) -> count of NULL -> value
    for (resp, typ, period), versions in history.items():
        for (_, old), (later_ts, new) in zip(versions, versions[1:]):
            if old is None and new is not None:
                filled[(resp, typ)] += 1
            elif old is not None and new is not None and str(old) != str(new):
                changed[(resp, typ)].append((later_ts - parse_period(period)).total_seconds() / 3600)
    compared = defaultdict(int)
    for (resp, typ, _), versions in history.items():
        compared[(resp, typ)] += max(len(versions) - 1, 0)
    return changed, filled, compared


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--since", default="2026-11-28", help="first retrieval day to include (UTC, YYYY-MM-DD)")
    args = parser.parse_args()
    since = datetime.strptime(args.since, "%Y-%m-%d").replace(tzinfo=timezone.utc)

    runs = load_runs(since)
    if not runs:
        raise SystemExit(f"no EIA raw files retrieved on/after {args.since} in {RAW_EIA}")
    print(f"{len(runs)} EIA runs since {args.since} "
          f"({min(runs):%Y-%m-%dT%H:%MZ} .. {max(runs):%Y-%m-%dT%H:%MZ})\n")

    print("1) Lateness: hours from retrieval back to the newest hour with a value")
    print(f"   {'region':<7}{'series':<7}{'runs':>5}{'min h':>8}{'median h':>10}{'max h':>8}")
    for key, values in sorted(lateness(runs).items()):
        values.sort()
        median = values[len(values) // 2]
        print(f"   {key[0]:<7}{key[1]:<7}{len(values):>5}{values[0]:>8.1f}{median:>10.1f}{values[-1]:>8.1f}")

    changed, filled, compared = revisions(runs)
    print("\n2) Do values change after they first appear? (same hour, consecutive runs)")
    print(f"   {'region':<7}{'series':<7}{'compared':>9}{'changed':>9}{'oldest change h':>17}{'NULL->value':>13}")
    for key in sorted(compared):
        ages = changed.get(key, [])
        oldest = f"{max(ages):.1f}" if ages else "-"
        print(f"   {key[0]:<7}{key[1]:<7}{compared[key]:>9}{len(ages):>9}{oldest:>17}{filled.get(key, 0):>13}")


if __name__ == "__main__":
    main()