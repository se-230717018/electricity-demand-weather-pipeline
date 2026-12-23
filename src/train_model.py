"""Baselines, honest tuning, one final test, the model and its card (Milestone M7).

Runs in run_pipeline.py after validate.py, on every run:

    python src/train_model.py            # needs PIPELINE_RUN_ID (set by run_pipeline.py)

Reads training_day read-only and writes models/ridge_day_ahead.joblib and models/ridge_day_ahead.json.
Every number in docs/model_report.md sections 4-11 comes from that card.

The rules (docs/model_report.md sections 4-5):
  split        by time: training = target days before TEST_START, final test = TEST_START and later, read once
  development  rolling origins on the training days only: the last DEV_YEARS 12-month blocks before TEST_START,
               each scored by a model fitted on the days before that block
  metric       MAPE of the daily mean demand (the card's target), chosen before any model; bias reported beside it
  model        per region: OneHot(weekday, month) + StandardScaler(numeric) + Ridge in one Pipeline; the target is
               log(demand of D / demand of D-2), so the model's zero is "same as two days ago"
  alpha        chosen on the development folds only (mean MAPE over the folds); the test set plays no part
  guard        a test row with a numeric input outside its region's training range falls back to the level baseline

Deterministic: Ridge has no randomness; the bootstrap uses a fixed seed. A fresh --skip-ingest run reproduces the card.
"""

import json
import os
import sys
from pathlib import Path

import joblib
import numpy as np
import pandas as pd
from sklearn.compose import make_column_transformer
from sklearn.linear_model import Ridge
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import OneHotEncoder, StandardScaler

from ceiling import summary as ceiling_summary
from explore import connect_ro, query

ROOT = Path(__file__).resolve().parent.parent
MODEL_DIR = ROOT / "models"
NAME = "ridge_day_ahead"

TEST_START = "2025-10-01"      # first day of the final test set (also ceiling.py's): the last 12 months of data
DEV_YEARS = 3                  # development folds: 2022-10..2023-09, 2023-10..2024-09, 2024-10..2025-09
ALPHAS = [0.01, 0.1, 1.0, 10.0, 100.0, 1000.0]
COMFORT_C = 18.0               # heating / cooling split from M4 section 6 (a fixed rule, not fitted)
OFFSET_DAYS = 28               # EIA's recent offset: median of actual / EIA over the last 28 days up to D-2
OFFSET_MIN_DAYS = 20           # ... needing at least 20 of them
N_BOOT = 10_000
SEED = 10
BLOCK = "week"                 # the resampled unit: whole calendar weeks (Monday-Sunday) of target days

CATEGORIES = ["weekday", "month"]
NUMERIC = ["lag7_ratio", "heat_lag2", "cool_lag2", "cool_max_lag2", "temp_mean_lag2", "is_holiday", "is_working_day"]
GUARDED = ["lag7_ratio", "temp_mean_lag2", "temp_max_lag2"]   # continuous inputs checked against the training range

DATA_SQL = """
SELECT respondent, target_day, target_mwh, eia_df_mwh, lag2_mwh, lag7_mwh,
       temp_mean_lag2, temp_max_lag2, weekday, month, is_holiday, is_working_day
FROM training_day
ORDER BY respondent, target_day
"""


def add_features(df: pd.DataFrame) -> pd.DataFrame:
    """Row-wise arithmetic and calendar-based history only: nothing here is fitted."""
    df = df.copy()
    df["target_day"] = pd.to_datetime(df["target_day"])
    df["y"] = np.log(df["target_mwh"] / df["lag2_mwh"])
    df["lag7_ratio"] = np.log(df["lag7_mwh"] / df["lag2_mwh"])
    df["heat_lag2"] = (COMFORT_C - df["temp_mean_lag2"]).clip(lower=0)
    df["cool_lag2"] = (df["temp_mean_lag2"] - COMFORT_C).clip(lower=0)
    df["cool_max_lag2"] = (df["temp_max_lag2"] - COMFORT_C).clip(lower=0)
    # EIA's recent offset, on the calendar: days D-2-27 .. D-2, whatever rows exist (never D-1 or D itself).
    parts = []
    for _, g in df.groupby("respondent"):
        ratio = (g["target_mwh"] / g["eia_df_mwh"]).set_axis(g["target_day"])
        ratio = ratio.asfreq("D")
        recent = ratio.shift(2).rolling(OFFSET_DAYS, min_periods=OFFSET_MIN_DAYS).median()
        parts.append(pd.Series(recent.reindex(g["target_day"]).to_numpy(), index=g.index))
    df["recent_offset"] = pd.concat(parts)
    df["week"] = df["target_day"].dt.to_period("W-SUN").astype(str)
    return df


def make_model(alpha: float):
    encode = make_column_transformer(
        (OneHotEncoder(handle_unknown="ignore"), CATEGORIES), (StandardScaler(), NUMERIC))
    return make_pipeline(encode, Ridge(alpha=alpha))


def ape(pred, actual):
    return (np.asarray(pred) - np.asarray(actual)) / np.asarray(actual) * 100


def mape(pred, actual) -> float:
    return float(np.mean(np.abs(ape(pred, actual))))


def dev_folds(train: pd.DataFrame):
    """The last DEV_YEARS 12-month blocks of the TRAINING days, each with the days before it."""
    end = pd.Timestamp(TEST_START)
    for back in range(DEV_YEARS, 0, -1):
        start = end - pd.DateOffset(years=back)
        stop = end - pd.DateOffset(years=back - 1)
        yield start, stop, train[train["target_day"] < start], train[(train["target_day"] >= start)
                                                                     & (train["target_day"] < stop)]


def level_baseline(train: pd.DataFrame, rows: pd.DataFrame) -> np.ndarray:
    """Training mean per weekday x month (one region's rows); falls back to the weekday mean if a cell is empty."""
    cell = train.groupby(["weekday", "month"])["target_mwh"].mean()
    day = train.groupby("weekday")["target_mwh"].mean()
    keys = list(zip(rows["weekday"], rows["month"]))
    return np.array([cell.get(k, day.get(k[0], train["target_mwh"].mean())) for k in keys])


def baselines(train: pd.DataFrame, rows: pd.DataFrame) -> dict:
    """Every baseline for `rows`, each fitted on `train` only (one region)."""
    offset = float((train["target_mwh"] / train["eia_df_mwh"]).median())
    return {
        "level (training mean per weekday x month)": level_baseline(train, rows),
        "persistence (same weekday, D-7)": rows["lag7_mwh"].to_numpy(),
        "EIA day-ahead (published)": rows["eia_df_mwh"].to_numpy(),
        "EIA, constant offset removed": rows["eia_df_mwh"].to_numpy() * offset,
        "EIA, recent offset removed": (rows["eia_df_mwh"] * rows["recent_offset"]).to_numpy(),
    }, offset


def choose_alpha(train: pd.DataFrame) -> tuple[float, dict]:
    """Mean MAPE over the development folds for every alpha; training days only."""
    scores = {}
    for alpha in ALPHAS:
        fold_scores = []
        for _, _, fit_rows, check_rows in dev_folds(train):
            model = make_model(alpha).fit(fit_rows[CATEGORIES + NUMERIC], fit_rows["y"])
            pred = check_rows["lag2_mwh"] * np.exp(model.predict(check_rows[CATEGORIES + NUMERIC]))
            fold_scores.append(mape(pred, check_rows["target_mwh"]))
        scores[alpha] = float(np.mean(fold_scores))
    return min(scores, key=scores.get), scores


def coefficients(model) -> dict:
    names = model[0].get_feature_names_out()
    return {n.split("__", 1)[1]: float(c) for n, c in zip(names, model[-1].coef_) if n.startswith("standardscaler")}


def paired_bootstrap(units, err_model, err_base, n=N_BOOT, seed=SEED):
    """MAPE(model) - MAPE(baseline), resampling whole units. Returns (difference, low, high)."""
    d = pd.DataFrame({"a": np.abs(err_model), "b": np.abs(err_base), "u": units})
    sums, counts = d.groupby("u")[["a", "b"]].sum(), d.groupby("u").size()
    keys = sums.index.to_numpy()
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, len(keys), size=(n, len(keys)))
    a, b, c = sums["a"].to_numpy(), sums["b"].to_numpy(), counts.to_numpy()
    diffs = (a[idx].sum(axis=1) - b[idx].sum(axis=1)) / c[idx].sum(axis=1)
    low, high = np.percentile(diffs, [2.5, 97.5])
    return round(float(d["a"].mean() - d["b"].mean()), 2), round(float(low), 2), round(float(high), 2)


def main() -> int:
    run_id = os.environ.get("PIPELINE_RUN_ID")
    if not run_id:
        print("STOP: PIPELINE_RUN_ID is not set; run this step through run_pipeline.py so the card names its run",
              file=sys.stderr)
        return 2
    con = connect_ro()
    try:
        data = add_features(query(con, DATA_SQL))
        ceiling = ceiling_summary(con) if not data.empty else {}   # training days only (section 7)
    finally:
        con.close()
    if data.empty:
        print("STOP: training_day is empty", file=sys.stderr)
        return 1

    test_start = pd.Timestamp(TEST_START)
    per_region, models, train_err, test_err = {}, {}, {}, {}
    test_frames, guard_total = [], 0
    for region, df in data.groupby("respondent"):
        train, test = df[df["target_day"] < test_start], df[df["target_day"] >= test_start]
        if test.empty or len(train) < 365 * (DEV_YEARS + 1):
            print(f"STOP: {region}: {len(train)} training and {len(test)} test days; not enough to split",
                  file=sys.stderr)
            return 1
        alpha, ladder = choose_alpha(train)

        # Coefficient stability across the development origins (diagnosis: too much variance?).
        fold_coefs = [coefficients(make_model(alpha).fit(f[CATEGORIES + NUMERIC], f["y"]))
                      for _, _, f, _ in dev_folds(train)]
        model = make_model(alpha).fit(train[CATEGORIES + NUMERIC], train["y"])
        coefs = coefficients(model)

        # A few rows decide everything? Refit without the 1 % of training rows with the largest residuals.
        resid = np.abs(train["y"] - model.predict(train[CATEGORIES + NUMERIC]))
        keep = resid <= np.quantile(resid, 0.99)
        coefs_trim = coefficients(make_model(alpha).fit(train.loc[keep, CATEGORIES + NUMERIC], train.loc[keep, "y"]))

        # Guard: inputs outside the training range fall back to the level baseline.
        lo, hi = train[GUARDED].min(), train[GUARDED].max()
        outside = ((test[GUARDED] < lo) | (test[GUARDED] > hi)).any(axis=1).to_numpy()

        base_test, offset = baselines(train, test)
        base_train, _ = baselines(train, train)
        raw = test["lag2_mwh"].to_numpy() * np.exp(model.predict(test[CATEGORIES + NUMERIC]))
        pred = np.where(outside, base_test["level (training mean per weekday x month)"], raw)
        fit_train = train["lag2_mwh"].to_numpy() * np.exp(model.predict(train[CATEGORIES + NUMERIC]))
        guard_total += int(outside.sum())

        forecasts_test = {"ridge (with guard)": pred, "ridge (no guard)": raw, **base_test}
        forecasts_train = {"ridge (no guard)": fit_train, **base_train}
        test_frames.append(pd.DataFrame({"respondent": region, "week": test["week"].to_numpy(),
                                         "actual": test["target_mwh"].to_numpy(),
                                         **{k: v for k, v in forecasts_test.items()}}))
        train_err[region] = {k: round(mape(v[~np.isnan(v)], train["target_mwh"].to_numpy()[~np.isnan(v)]), 3)
                             for k, v in forecasts_train.items()}
        models[region] = model
        per_region[region] = {
            "training_days": int(len(train)), "test_days": int(len(test)),
            "alpha": alpha, "alpha_ladder_dev_mape": {str(a): round(s, 3) for a, s in ladder.items()},
            "coefficients": {k: round(v, 4) for k, v in coefs.items()},
            "coefficients_by_dev_origin": [{k: round(v, 4) for k, v in c.items()} for c in fold_coefs],
            "coefficients_without_top1pct_residuals": {k: round(v, 4) for k, v in coefs_trim.items()},
            "eia_constant_offset": round(offset, 4),
            "guard_range": {c: [round(float(lo[c]), 4), round(float(hi[c]), 4)] for c in GUARDED},
            "guard_fallbacks": int(outside.sum()),
            "test_mape": {k: round(mape(v, test["target_mwh"]), 3) for k, v in forecasts_test.items()},
        }

    test_all = pd.concat(test_frames, ignore_index=True)
    names = [c for c in test_all.columns if c not in ("respondent", "week", "actual")]
    metrics = {n: round(mape(test_all[n], test_all["actual"]), 3) for n in names}
    bias = {n: round(float(np.mean(ape(test_all[n], test_all["actual"]))), 3) for n in names}
    train_all = {n: round(float(np.mean([train_err[r][n] for r in train_err if n in train_err[r]])), 3)
                 for n in train_err[next(iter(train_err))]}

    baseline_names = [n for n in names if not n.startswith("ridge")]
    best_baseline = min(baseline_names, key=metrics.get)
    unit = test_all["respondent"] + " " + test_all["week"]   # a region-week: neighbouring days move together
    err_model = ape(test_all["ridge (with guard)"], test_all["actual"])
    diff = paired_bootstrap(unit, err_model, ape(test_all[best_baseline], test_all["actual"]))
    diff_level = paired_bootstrap(unit, err_model, ape(test_all["level (training mean per weekday x month)"],
                                                     test_all["actual"]))

    train_days = data[data["target_day"] < test_start]["target_day"]
    test_days = data[data["target_day"] >= test_start]["target_day"]
    card = {
        "target": "mean hourly trusted actual demand (EIA D, MWh) of local day D, over the hours where D and EIA's "
                  "day-ahead forecast are both trusted; only days with >= 20 such hours (training_day.target_mwh)",
        "unit": "one region (NYIS, ERCO, CISO) x one local calendar day D",
        "prediction_time": "D-1 at 10:00, the region's local clock; horizon: the whole of day D",
        "built_from_run_id": run_id,
        "training_window": [train_days.min().strftime("%Y-%m-%d"), train_days.max().strftime("%Y-%m-%d")],
        "test_window": [test_days.min().strftime("%Y-%m-%d"), test_days.max().strftime("%Y-%m-%d")],
        "training_entities": sorted(per_region), "test_entities": sorted(per_region),
        "rows": {"training": int(len(train_days)), "test": int(len(test_days))},
        "features": CATEGORIES + NUMERIC,
        "model": "per region: OneHotEncoder(weekday, month) + StandardScaler(numeric) + Ridge, one sklearn Pipeline; "
                 "target log(demand D / demand D-2), prediction = demand D-2 x exp(model)",
        "settings": {r: {"alpha": per_region[r]["alpha"]} for r in per_region},
        "settings_chosen_by": f"per region, mean MAPE over {DEV_YEARS} rolling 12-month origins inside the training "
                              f"days (the last {DEV_YEARS} years before {TEST_START}), each fitted only on the days "
                              f"before its block; grid alpha in {ALPHAS}; the test set played no part",
        "baselines": {
            "level (training mean per weekday x month)": "mean target per region, weekday and month, training rows",
            "persistence (same weekday, D-7)": "lag7_mwh",
            "EIA day-ahead (published)": "eia_df_mwh",
            "EIA, constant offset removed": {r: per_region[r]["eia_constant_offset"] for r in per_region},
            "EIA, recent offset removed": f"eia_df_mwh x median(actual / EIA) over the {OFFSET_DAYS} calendar days "
                                          f"ending D-2 (>= {OFFSET_MIN_DAYS} days)",
        },
        "metrics": {"metric": "MAPE (%) of the daily mean demand, final test set, all regions pooled",
                    **metrics, "per_region": {r: per_region[r]["test_mape"] for r in per_region},
                    "bias_mean_signed_pct_error": bias},
        "training_error": {"metric": "MAPE (%) on the training rows, mean of the three regions", **train_all,
                           "per_region": train_err},
        "uncertainty": {
            "best_baseline": best_baseline,
            "model_minus_best_baseline": {"difference": diff[0], "ci95": [diff[1], diff[2]]},
            "model_minus_level": {"difference": diff_level[0], "ci95": [diff_level[1], diff_level[2]]},
            "method": f"paired bootstrap of MAPE(model with guard) - MAPE(baseline), {N_BOOT:,} resamples, seed "
                      f"{SEED}, resampling whole region-weeks ({unit.nunique()} of them): demand moves in multi-day "
                      f"weather spells, so single days are not independent",
        },
        "ceiling": ceiling,
        "guard": f"a test row with lag7_ratio, temp_mean_lag2 or temp_max_lag2 outside its region's training range "
                 f"uses the level baseline; {guard_total} of {len(test_all)} test rows fell back",
        "per_region": per_region,
        "known_limits": "No weather forecast: the model knows weather only up to D-2, so it cannot see a heat wave or "
                        "cold snap coming (docs/model_report.md section 7). Lags use EIA values as revised, not as "
                        "first published. One weather point per region. EIA's own forecast, corrected for its recent "
                        "offset, is a far stronger opponent; do not use this model instead of it.",
    }

    MODEL_DIR.mkdir(exist_ok=True)
    joblib.dump(models, MODEL_DIR / f"{NAME}.joblib")
    (MODEL_DIR / f"{NAME}.json").write_text(json.dumps(card, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    width = max(len(n) for n in names)
    print(f"{'forecast':<{width}}  test MAPE  bias   train MAPE")
    for n in names:
        train_text = f"{train_all[n]:>9.3f}" if n in train_all else f"{'-':>9}"
        print(f"{n:<{width}}  {metrics[n]:>8.3f}  {bias[n]:>+6.2f}  {train_text}")
    alphas = ", ".join(f"{r} {per_region[r]['alpha']}" for r in per_region)
    print(f"alpha: {alphas}; guard fallbacks: {guard_total}")
    print(f"model - {best_baseline}: {diff[0]} [{diff[1]}, {diff[2]}]")
    print(f"card: models/{NAME}.json (run {run_id})")
    print("STATUS: COMPLETE")
    return 0


if __name__ == "__main__":
    sys.exit(main())
