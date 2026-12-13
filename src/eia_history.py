"""Has any EIA region attribute changed between retrievals? (Milestone M6, docs/design.md section 3)

Reads the raw EIA files only (no database): for every respondent, every distinct respondent-name
EIA returned, and in how many retrievals it appeared. Also type names and units.

    python src/eia_history.py
"""
import collections
import json
import pathlib

files = sorted(pathlib.Path("data/raw/eia").glob("*.json"))
retrievals = sorted({p.stem.split("_", 1)[0] for p in files})  # 20261010T154440Z_CISO_page001 -> timestamp

names = collections.defaultdict(lambda: collections.defaultdict(set))  # respondent -> name -> retrieval times
types = collections.defaultdict(set)                                   # type code -> type names
units = set()
for p in files:
    ts = p.stem.split("_", 1)[0]
    for rec in json.loads(p.read_text(encoding="utf-8"))["response"]["data"]:
        names[rec.get("respondent")][rec.get("respondent-name")].add(ts)
        types[rec.get("type")].add(rec.get("type-name"))
        units.add(rec.get("value-units"))

print(f"{len(files)} raw files, {len(retrievals)} retrieval times, {retrievals[0]} .. {retrievals[-1]}")
for code in sorted(names, key=str):
    for name, seen in sorted(names[code].items(), key=lambda kv: str(kv[0])):
        print(f"{code}: {name!r} in {len(seen)} retrievals ({min(seen)} .. {max(seen)})")
print("type names:", {t: sorted(n, key=str) for t, n in sorted(types.items(), key=lambda kv: str(kv[0]))})
print("value-units:", sorted(units, key=str))