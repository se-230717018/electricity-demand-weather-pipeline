"""Estimate the ceiling of the day-ahead problem (Milestone M7, docs/model_report.md section 7).

Run from the repository root, after build_training.py:

    python src/ceiling.py
    python src/ceiling.py --test-start 2025-10-01   # first day of the final test set (never read here)

Question: how low can the error go with the data we store, and what is the missing information worth?
The same model is trained several times. Each rung adds information an operator does NOT have at D-1 10:00:

  A  known at D-1 10:00     exactly the features of training_day
  B  A + demand of D-1      yesterday complete, no publication delay
  C  A + weather of D       a perfect weather forecast
  D  A + both               everything our database knows about D except its demand

Rungs B, C and D are leaks on purpose. They measure a ceiling; they are never candidate models.
Two model families are used, so that the answer does not depend on one of them being too weak.
Settings are fixed, not tuned: this is an estimate, not a proof.

The final test set stays closed: only target days before --test-start are read. The last SCORED_YEARS
12-month blocks before it are scored, each by a model trained only on the days before that block.
Every row of the output is scored on exactly the same days. The database is opened read-only.
"""

import argparse
import sqlite3
import sys

import numpy as np
import pandas as pd
from sklearn.compose import make_column_transformer
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.linear_model import Ridge
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import OneHotEncoder, StandardScaler

from explore import connect_ro, query

TEST_START = "2025-10-01"
SCORED_YEARS = 3
MIN_HOURS = 20        # the coverage rule of training_day (M4)
COMFORT_C = 18.0      # demand rises on both sides of about 15-18 C (M4 section 6)
SEED = 0
OFFSET_DAYS = 28      # EIA's recent offset: median of the last 28 valid days known at D-1 10:00

# training_day plus the two things nobody knows at D-1 10:00: demand of D-1 and weather of D.
DATA_SQL = """
WITH day_stats AS (
    SELECT h.region_key, dd.local_date,
           SUM(h.demand_mwh IS NOT NULL)    AS demand_n,
           AVG(h.demand_mwh)                AS demand_mean,
           SUM(h.temperature_c IS NOT NULL) AS temp_n,
           AVG(h.temperature_c)             AS temp_mean,
           MAX(h.temperature_c)             AS temp_max,
           MIN(h.temperature_c)             AS temp_min,
           AVG(h.humidity_pct)              AS humidity_mean
    FROM fact_region_hour h
    JOIN dim_date dd ON dd.date_key = h.date_key
    GROUP BY h.region_key, dd.local_date
)
SELECT t.respondent, t.target_day, t.target_mwh, t.eia_df_mwh, t.lag2_mwh, t.lag7_mwh,
       t.temp_mean_lag2, t.temp_max_lag2, t.weekday, t.month, t.is_holiday, t.is_working_day,
       y.demand_mean AS lag1_mwh,
       w.temp_mean AS temp_mean_d, w.temp_max AS temp_max_d, w.temp_min AS temp_min_d,
       w.humidity_mean AS humidity_d,
       f.ape_sum / f.pair_hours AS eia_hourly_ape
FROM training_day t
JOIN day_stats y ON y.region_key = t.region_key AND y.local_date = date(t.target_day, '-1 day')
                AND y.demand_n >= :min_hours
JOIN day_stats w ON w.region_key = t.region_key AND w.local_date = t.target_day
                AND w.temp_n >= :min_hours
JOIN fact_region_day f ON f.region_key = t.region_key AND f.date_key = t.target_date_key
WHERE t.target_day < :test_start
ORDER BY t.respondent, t.target_day
"""

CATEGORIES = ["weekday", "month"]
KNOWN = ["lag7_ratio", "heat_lag2", "cool_lag2", "cool_max_lag2", "temp_mean_lag2", "is_holiday", "is_working_day"]
YESTERDAY = ["lag1_ratio"]
WEATHER = ["heat_d", "cool_d", "cool_max_d", "temp_mean_d", "temp_min_d", "humidity_d"]
RUNGS = [
    ("A  known at D-1 10:00", KNOWN),
    ("B  A + demand of D-1", KNOWN + YESTERDAY),
    ("C  A + weather of D", KNOWN + WEATHER),
    ("D  A + both", KNOWN + YESTERDAY + WEATHER),
]


def add_features(df: pd.DataFrame) -> pd.DataFrame:
    """Row-wise arithmetic only: nothing here is fitted, so nothing can leak between days."""
    df = df.copy()
    # Demand is modelled relative to D-2, the latest day known, so slow growth (ERCO) is not a problem.
    df["y"] = np.log(df["target_mwh"] / df["lag2_mwh"])
    df["lag7_ratio"] = np.log(df["lag7_mwh"] / df["lag2_mwh"])
    df["lag1_ratio"] = np.log(df["lag1_mwh"] / df["lag2_mwh"])
    for name, col in (("lag2", "temp_mean_lag2"), ("d", "temp_mean_d")):
        df[f"heat_{name}"] = (COMFORT_C - df[col]).clip(lower=0)
        df[f"cool_{name}"] = (df[col] - COMFORT_C).clip(lower=0)
    df["cool_max_lag2"] = (df["temp_max_lag2"] - COMFORT_C).clip(lower=0)
    df["cool_max_d"] = (df["temp_max_d"] - COMFORT_C).clip(lower=0)
    # EIA's offset drifts (CISO), so it is also measured on recent days only, never later than D-2.
    ratio = df["target_mwh"] / df["eia_df_mwh"]
    df["recent_offset"] = ratio.groupby(df["respondent"]).transform(
        lambda r: r.shift(2).rolling(OFFSET_DAYS).median())
    return df


def linear(columns):
    encode = make_column_transformer(
        (OneHotEncoder(handle_unknown="ignore"), CATEGORIES), (StandardScaler(), columns))
    return make_pipeline(encode, Ridge(alpha=1.0))


def trees(columns):
    encode = make_column_transformer(
        (OneHotEncoder(handle_unknown="ignore", sparse_output=False), CATEGORIES), ("passthrough", columns))
    return make_pipeline(encode, HistGradientBoostingRegressor(
        loss="absolute_error", learning_rate=0.05, max_iter=300, max_leaf_nodes=15,
        min_samples_leaf=20, random_state=SEED))


FAMILIES = [("linear", linear), ("trees", trees)]


def blocks(test_start: str):
    """The last SCORED_YEARS 12-month blocks before the test set, oldest first."""
    end = pd.Timestamp(test_start)
    for back in range(SCORED_YEARS, 0, -1):
        yield ((end - pd.DateOffset(years=back)).strftime("%Y-%m-%d"),
               (end - pd.DateOffset(years=back - 1)).strftime("%Y-%m-%d"))


def score_region(df: pd.DataFrame, test_start: str) -> pd.DataFrame:
    """Absolute percentage error of every rung and reference, one row per scored day."""
    parts = []
    for start, end in blocks(test_start):
        train = df[df["target_day"] < start]
        test = df[(df["target_day"] >= start) & (df["target_day"] < end)]
        if len(train) < 365 or test.empty:
            raise ValueError(f"not enough days to train before {start}: {len(train)}")
        actual = test["target_mwh"]
        offset = (train["target_mwh"] / train["eia_df_mwh"]).median()   # fitted on training days only
        pred = {
            "persistence (D-7)": test["lag7_mwh"],
            "EIA day-ahead": test["eia_df_mwh"],
            "EIA, constant offset removed": test["eia_df_mwh"] * offset,
            "EIA, recent offset removed": test["eia_df_mwh"] * test["recent_offset"],
        }
        for family, make in FAMILIES:
            for rung, columns in RUNGS:
                model = make(columns).fit(train[CATEGORIES + columns], train["y"])
                pred[f"{rung} [{family}]"] = test["lag2_mwh"] * np.exp(model.predict(test[CATEGORIES + columns]))
        ape = pd.DataFrame({name: (p - actual).abs() / actual * 100 for name, p in pred.items()})
        ape["eia_hourly"] = test["eia_hourly_ape"]
        parts.append(ape)
    return pd.concat(parts)


def summary(con) -> dict:
    """The numbers of docs/model_report.md section 7, for the model card (train_model.py). Never reads the test set."""
    data = add_features(query(con, DATA_SQL, {"min_hours": MIN_HOURS, "test_start": TEST_START}))
    mape, hourly, tree_gap = {}, {}, 0.0
    for region, df in data.groupby("respondent"):
        means = score_region(df, TEST_START).mean()
        mape[region] = {name.replace(" [linear]", ""): round(float(v), 2) for name, v in means.items()
                        if name != "eia_hourly" and not name.endswith("[trees]")}
        hourly[region] = round(float(means["eia_hourly"]), 2)
        tree_gap = max([tree_gap] + [abs(float(means[f"{rung} [linear]"] - means[f"{rung} [trees]"]))
                                     for rung, _ in RUNGS])
    # EIA's published forecast in CISO: mean signed % error per half-year (negative = forecast too low).
    ciso = data[data["respondent"] == "CISO"]
    day = pd.to_datetime(ciso["target_day"])
    half = day.dt.year.astype(str) + "-H" + ((day.dt.month > 6) + 1).astype(str)
    drift = ((ciso["eia_df_mwh"] / ciso["target_mwh"] - 1) * 100).groupby(half).mean()
    return {
        "method": f"src/ceiling.py: MAPE (%) of the daily mean demand over the last {SCORED_YEARS} 12-month blocks "
                  f"before {TEST_START}, each scored by a ridge fitted on earlier days; the test set is not read. "
                  "Rungs B, C and D use information nobody has at D-1 10:00 and are never candidate models",
        "mape": mape,
        "largest_gap_ridge_vs_trees_points": round(tree_gap, 2),
        "eia_published_hour_by_hour_mape": hourly,
        "ciso_eia_published_bias_by_half_year_pct": {k: round(float(v), 2) for k, v in drift.items()},
    }


def day_arg(text: str) -> str:
    try:
        return pd.to_datetime(text, format="%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError:
        raise argparse.ArgumentTypeError("expected YYYY-MM-DD, e.g. 2025-10-01") from None


def main() -> int:
    parser = argparse.ArgumentParser(description="Estimate the ceiling of the day-ahead problem (M7).")
    parser.add_argument("--test-start", type=day_arg, default=TEST_START,
                        help="first day of the final test set; no day from here on is read")
    args = parser.parse_args()

    con = connect_ro()
    try:
        data = query(con, DATA_SQL, {"min_hours": MIN_HOURS, "test_start": args.test_start})
    except (sqlite3.Error, pd.errors.DatabaseError) as exc:
        print(f"STOP: cannot read training_day (run python src/build_training.py first): {exc}")
        return 1
    finally:
        con.close()
    if data.empty:
        print(f"STOP: training_day has no day before {args.test_start}")
        return 1
    data = add_features(data)

    try:
        scores = {region: score_region(df, args.test_start) for region, df in data.groupby("respondent")}
    except ValueError as exc:
        print(f"STOP: {exc}")
        return 1

    regions = list(scores)
    first = next(iter(blocks(args.test_start)))[0]
    print(f"Scored days: {first} to the day before {args.test_start} "
          f"({', '.join(f'{r} {len(scores[r]):,}' for r in regions)}); final test set not read")
    print("Error: MAPE of the daily mean demand, % (every row on the same days)\n")
    print("| Information | " + " | ".join(regions) + " |")
    print("|---|" + "---|" * len(regions))
    for name in scores[regions[0]].columns.drop("eia_hourly"):
        print(f"| {name} | " + " | ".join(f"{scores[r][name].mean():.2f}" for r in regions) + " |")

    print("\nThe same EIA forecast, two ways of scoring it:")
    for r in regions:
        print(f"  {r}: hour by hour {scores[r]['eia_hourly'].mean():.2f} % · "
              f"daily mean {scores[r]['EIA day-ahead'].mean():.2f} %")
    print("STATUS: COMPLETE")
    return 0


if __name__ == "__main__":
    sys.exit(main())