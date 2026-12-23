# Model Report — Electricity Demand and Weather Pipeline

Every number in this report comes from the pipeline: the row counts of section 2 are printed by `src/build_training.py`, and
the numbers of sections 4–11 are in the model card [`models/ridge_day_ahead.json`](../models/ridge_day_ahead.json), written by
`src/train_model.py`. The only exception is the failure drill in section 2, which is a dated record.

## 1. The problem card

| Row | Answer |
|---|---|
| Unit | One region (NYIS, ERCO, CISO) × one local calendar day D. |
| Target | Mean hourly trusted actual demand (D, MWh) of day D, over the hours where both D and EIA's day-ahead forecast (DF) are trusted. A day counts only with ≥ 20 such hours (the M4 coverage rule, `fact_region_day.is_valid_day`). A mean, not a sum, so 23-, 24- and 25-hour days (DST) and 20-hour days are comparable. |
| Prediction time and horizon | D−1 at 10:00, the region's local clock: the moment a day-ahead forecast is useful for next-day planning. Horizon: the whole of the next local day. |
| Known at that time | Demand up to and including D−2 (D−1 is still running at 10:00, and EIA data arrives late). Weather observed up to D−2. The calendar of D (weekday, month, season, US federal holiday, working day). **Not known:** D's own demand and D's own weather; we do not store weather forecasts. |
| Decision it serves | A grid operator's next-day plan: how much generation to commit for D. The question is whether our weather and calendar features add anything to the forecast EIA already publishes. |
| Cost of errors | Not symmetric. Under-forecasting is worse: the shortfall has to be met by expensive fast-start plants or imports, and in the worst case by load shedding. Over-forecasting costs unused reserve, which is cheaper. We still report a symmetric metric (section 4) and state the bias separately. |
| Baselines to beat | (1) **Level:** the training mean per region × weekday × month. (2) **Persistence:** the same weekday a week earlier (`lag7_mwh`). (3) **Domain:** EIA's own day-ahead forecast (`eia_df_mwh`), the forecast an operator actually has. |

The target is not rare: every valid region-day is one prediction (8,690 rows, section 2). Neighbouring days are
not independent, because demand moves in multi-day weather spells. That is why the uncertainty in section 9
resamples whole blocks of days, not single rows.

## 2. The training table

**Step:** `src/build_training.py`, in `run_pipeline.py` after `build_serving.py` and before validation, followed by
`src/validate_training.py`. It reads only the serving layer (`fact_region_hour`, `dim_date`, `dim_region`).
One transaction: `BEGIN`, drop, recreate, insert, `COMMIT`; on any error `ROLLBACK`, and the previous table is kept.
Every value reaches SQL through a named placeholder (`:min_hours`, `:prediction_hour`).

**Grain:** one row per region per target local day D (written in the `CREATE TABLE` comment).

| | |
|---|---|
| Rows | 8,690: CISO 2,900, ERCO 2,900, NYIS 2,890 |
| Target days | 2019-01-08 .. 2026-12-22 |
| Valid region-days in the serving layer | 8,712 |
| Dropped | 22. Twenty are the first days of the data (1–7 Jan 2019, no D−7 yet; NYIS 3 Jan was not a valid day). Two are NYIS days (2026-02-11, 2026-02-16) whose D−2 or D−7 had fewer than 20 trusted hours. |

The row counts and the dropped days are printed by `python src/build_training.py` on every run.

**Features as of the prediction time.** "Two days ago" and "a week ago" come from the calendar
(`date(target_day, '-2 day')`), not from the previous row, so a missing day can never shift a lag.
Every lagged feature stores the day it came from (`lag2_day`, `lag7_day`, `weather_day`).

**STOP checks** (`src/validate_training.py`; exit 1 stops the pipeline):

| Check | Rule |
|---|---|
| Not empty | `training_day` has rows |
| Valid unit | every row is a region-day with `is_valid_day = 1` in `fact_region_day` |
| Lag 2 | `lag2_day = date(target_day, '-2 day')` |
| Lag 7 | `lag7_day = date(target_day, '-7 day')` |
| Weather | `weather_day = date(target_day, '-2 day')` |
| Prediction time | no feature day on or after D−1 (`date(prediction_time_local)`) |
| One row per unit | no duplicate (region, target day) |

**Failure drill.** We broke the step on purpose: a copy of `build_training.py` took "yesterday" (D−1) instead of
D−2 for the demand lag, the most natural leak in a day-ahead problem. The drill was recorded on 12 December 2026, when the table ended on
2026-09-30 and had 8,443 rows. The broken step itself did not notice:

```
training_day: 8443 rows, 2019-01-08 .. 2026-09-30 (8465 valid region-days, 22 without complete D-2 / D-7 / weather)
exit 0
```

The STOP checks caught it on every row:

```
  STOP (8443 bad) lag2_day = target_day - 2 days
  STOP (8443 bad) no feature day after the prediction time (D-1 10:00)
STOP: training_day failed 2 check(s): lag2_day = target_day - 2 days; no feature day after the prediction time (D-1 10:00)
exit 1
```

After restoring the step, all 7 checks passed (exit 0) and the drill copy was deleted.

## 3. Leakage audit

The model uses nine features: `weekday`, `month`, `lag7_ratio`, `heat_lag2`, `cool_lag2`, `cool_max_lag2`, `temp_mean_lag2`,
`is_holiday`, `is_working_day`. The first table covers them and the stored columns they are built from; the second covers every
statistic, threshold and baseline.

| Feature | Comes from (table, column) | Becomes known at | Known by the prediction time (D−1 10:00)? | Fitted on |
|---|---|---|---|---|
| `lag2_mwh` (input of `lag7_ratio`; the forecast is written relative to it) | `fact_region_hour.demand_mwh`, day D−2 | end of D−2, plus EIA's publication delay | **Almost.** D−2 ended 10 h before the prediction. The newest D hour was at most 1.7 h old at retrieval, so D−2 has arrived by then. But EIA revised 20 D values after they first appeared, the oldest 12.6 h after the hour (`docs/pipeline.md`, delay table), and the table uses the value as it is now, after revision, not the value that existed at D−1 10:00. The last hours of D−2 can still change after the prediction. | not fitted (mean of one day's hours) |
| `lag7_mwh` (input of `lag7_ratio`; persistence baseline) | `fact_region_hour.demand_mwh`, day D−7 | end of D−7 | Yes, 6 days before the prediction | not fitted |
| **`lag7_ratio`** = log(`lag7_mwh` / `lag2_mwh`) | `training_day.lag7_mwh`, `training_day.lag2_mwh` | when `lag2_mwh` is known | **Almost**, for the same reason as `lag2_mwh` | not fitted (row-wise arithmetic) |
| **`temp_mean_lag2`**, `temp_max_lag2` (the second only as input of `cool_max_lag2` and of the guard) | `fact_region_hour.temperature_c`, day D−2 | end of D−2, then Open-Meteo's archive delay | **Almost.** At D−1 10:00 the D−2 weather exists, but it is provisional: the reanalysis (ERA5) lags about 6 days, and only values older than 8 days never changed between retrievals (`docs/pipeline.md`). The table holds the final value, not the provisional one an operator would have seen. For a daily mean the difference is small, but we did not measure it. | not fitted |
| **`heat_lag2`** = max(0, 18 − `temp_mean_lag2`), **`cool_lag2`** = max(0, `temp_mean_lag2` − 18), **`cool_max_lag2`** = max(0, `temp_max_lag2` − 18) | `training_day.temp_mean_lag2`, `training_day.temp_max_lag2` | when the D−2 weather is known | **Almost**, for the same reason as `temp_mean_lag2` | not fitted (row-wise arithmetic with a fixed 18 °C, see below) |
| **`weekday`**, **`month`** (`season` is stored, not used by the model) | `dim_date`, day D | known in advance | Yes | not fitted (calendar rule); the one-hot encoder: training rows (inside the Pipeline) |
| **`is_holiday`**, **`is_working_day`** | `dim_date` (US federal holiday calendar), day D | known in advance | Yes | not fitted (fixed calendar) |
| `region` | `dim_region.respondent` | fixed | Yes | not a feature: one Pipeline per region |
| `eia_df_mwh` (baseline, not a feature) | `fact_region_hour.forecast_mwh`, day D | EIA labels it a day-ahead forecast, issued before D | **Almost.** We take EIA's label on trust: our pipeline only sees a DF hour once the API returns it (the newest DF hour was at most 7.4 h old at retrieval), so we cannot verify when it was issued. | not fitted |

**Statistics, thresholds and baselines:**

| Statistic | Used for | Uses only what was known? | Fitted on |
|---|---|---|---|
| Scaler (mean and standard deviation of the seven numeric features) and one-hot encoder | model inputs | Yes | **training rows only** (inside the Pipeline; in the development folds, only the days before the fold) |
| Imputer | — | — | none: `training_day` has no NULL (`NOT NULL` columns), incomplete days are dropped (section 2) |
| Ridge coefficients and the penalty α | model | Yes | **training rows only**; α on the development folds inside them (section 5) |
| 18 °C split | `heat_lag2`, `cool_lag2`, `cool_max_lag2` | Yes | not fitted: the usual comfort temperature, taken over from M4. M4 did look at the whole data, including days now in the test set, but the value was not tuned on any rows |
| Coverage rule (≥ 20 hours) | target and lags | Yes | not fitted: a fixed rule from M4, not tuned on the test set |
| Guard range (minimum and maximum of `lag7_ratio`, `temp_mean_lag2`, `temp_max_lag2`) | fallback to the level baseline | Yes | **training rows only** |
| Level baseline (mean per region × weekday × month) | baseline, and the guard's fallback | Yes | **training rows only** |
| EIA's constant offset (median of actual / EIA per region) | baseline | Yes | **training rows only** |
| EIA's recent offset (median of actual / EIA over the 28 days ending D−2) | baseline | **Almost**, for the same reason as `lag2_mwh` | not fitted: a rolling value. For a test day it uses the days before it up to D−2, as an operator could, never D−1, D or later. The 28 and 20 days are fixed, not tuned on the test set |

**Features removed, and why:**

| Removed | Why |
|---|---|
| Temperature, humidity, precipitation of D | Not known at D−1 10:00. Using the observed weather of D would give the model "perfect knowledge" of tomorrow's weather, which no operator has. Our pipeline stores observed weather, not forecasts. This is the biggest leak in the problem, and the reason the model may not beat EIA (section 7). |
| Demand of D−1 (`lag1`) | D−1 is still running at 10:00, and its last hours have not arrived from EIA. The failure drill (section 2) shows the STOP check that keeps it out. |
| `eia_df_mwh` as a feature | EIA's forecast of D is used as a **baseline only**. Feeding it into the model would turn the question "can weather and calendar beat EIA?" into "can we correct EIA?", a different question. |

## 4. Baselines and evaluation design

All numbers in sections 4–6 come from the model card [`models/ridge_day_ahead.json`](../models/ridge_day_ahead.json),
written by `src/train_model.py` in pipeline run `cf40211f`.

**Baselines.** Named in the problem card before any model was fitted, and every one fitted on training rows only:

| Baseline | Definition | Fitted on |
|---|---|---|
| Level | training mean of the target per region × weekday × month | training rows |
| Persistence | the same weekday a week earlier (`lag7_mwh`) | not fitted |
| EIA day-ahead (published) | `eia_df_mwh`, EIA's own forecast of D | not fitted |
| EIA, constant offset removed | `eia_df_mwh` × median(actual / EIA) per region: CISO 1.0163, ERCO 0.9971, NYIS 1.0233 | training rows |
| EIA, recent offset removed | `eia_df_mwh` × median(actual / EIA) over the 28 calendar days ending D−2 (at least 20 of them) | not fitted: a rolling value of days known at D−1 10:00 (section 7) |

**Split: by time, because the card is a forecast.** Training: target days 2019-01-08 … 2025-09-30 (7,365 rows).
Final test set: 2025-10-01 … 2026-12-22 (1,325 rows), the same start as `ceiling.py`, which never read it. Never a
shuffled split: a shuffled split would let the model learn from days after the ones it is tested on.

**Development scheme: rolling origins inside the training days.** The last three 12-month blocks before the test set
(2022-10 … 2023-09, 2023-10 … 2024-09, 2024-10 … 2025-09), each scored by a model fitted only on the days before that
block. Every choice (the penalty α) is made on these three folds; the test set plays no part in it.

**Final test set.** Its start (2025-10-01) is fixed; it is evaluated once per pipeline run, after every setting is
chosen, and nothing is chosen on it. Because the schedule keeps running, new days join the end of the test set; the
card records its window.

**Metric: MAPE of the daily mean demand,** chosen before the model. The decision is a next-day plan in three regions of
very different size (CISO, ERCO, NYIS), so the error is read as a share of demand, and it is the metric the ceiling uses
(section 7). The card states the cost of errors is not symmetric (under-forecasting is worse), so the **bias** (mean
signed percentage error; negative = under-forecast) is reported next to it.

## 5. Models and tuning

**One model family, as one pipeline per region:** `OneHotEncoder(weekday, month)` + `StandardScaler` (numeric features)
+ `Ridge`, a scikit-learn `Pipeline` fitted on training rows only, so the encoder and the scaler never see a test row.

**The target is written relative to a baseline:** `y = log(demand of D / demand of D−2)`, and the forecast is
`demand of D−2 × exp(model)`. The model's zero is "the same as two days ago"; each coefficient is an adjustment to that.

**Features** (the leakage audit, section 3): `weekday`, `month`, `lag7_ratio` = log(D−7 / D−2), `heat_lag2` and
`cool_lag2` (degrees below / above 18 °C on D−2), `cool_max_lag2`, `temp_mean_lag2`, `is_holiday`, `is_working_day`.
The 18 °C split is a fixed rule from M4 (section 6), not fitted.

**The setting: α, chosen per region on the development folds only.** Grid α ∈ {0.01, 0.1, 1, 10, 100, 1000}; the α with
the lowest mean MAPE over the three folds:

| α | 0.01 | 0.1 | 1 | 10 | 100 | 1000 | chosen |
|---|---|---|---|---|---|---|---|
| CISO (dev MAPE %) | 3.434 | 3.434 | 3.433 | **3.426** | 3.496 | 4.208 | 10 |
| ERCO | 4.937 | 4.936 | 4.933 | 4.912 | **4.863** | 4.903 | 100 |
| NYIS | 4.792 | 4.791 | 4.783 | **4.729** | 4.773 | 5.189 | 10 |

The chosen α is then refitted on all training days and tested once. We report only the final test set, not rolling-origin
results, so the choice does not need to be nested; the folds above are the selection evidence.

**Guard.** A test row whose `lag7_ratio`, `temp_mean_lag2` or `temp_max_lag2` lies outside its region's training range
uses the level baseline instead: 5 of 1,325 test rows fell back (CISO 2, ERCO 0, NYIS 3). Both the guarded and the
unguarded model are in the results.

**Not tried:** trees (a second family is optional; `ceiling.py` found trees no better than ridge on the same features,
section 7), and EIA's forecast as a feature (removed in the audit, section 3).

## 6. Diagnosis

| Forecast | Training error (MAPE %) | Test error (MAPE %) |
|---|---|---|
| Ridge (no guard) | 4.482 | 4.215 |
| Ridge (with guard) | — | 4.230 |
| Level | 6.858 | 9.983 |
| Persistence (D−7) | 7.147 | 6.820 |
| EIA day-ahead (published) | 2.480 | 4.135 |
| EIA, constant offset removed | 2.026 | 3.324 |
| EIA, recent offset removed | 1.657 | 1.634 |

Training errors are the mean of the three regions' MAPE on their training rows; test errors are pooled over all test rows.

**Diagnosis: too little information, not too much variance and not a few rows.**

- **Not too much variance.** The training error (4.482 %) is not below the test error (4.215 %). The penalty barely
  matters: from α = 0.01 to α = 10 the development MAPE hardly changes (CISO 3.434 → 3.426, NYIS 4.792 → 4.729). The coefficients hardly move between the three development origins: NYIS `cool_lag2` −0.0572,
  −0.0510, −0.0519; ERCO `heat_lag2` −0.0363, −0.0344, −0.0345.
- **Not a few rows.** Refitting without the 1 % of training rows with the largest residuals leaves the coefficients
  almost unchanged (NYIS `cool_lag2` −0.0501 → −0.0502, ERCO `heat_lag2` −0.0349 → −0.0336; the largest relative change
  is CISO `cool_lag2`, −0.0142 → −0.0117). A robust loss would not change the answer.
- **Too little information.** The test errors per region (CISO 3.485 %, ERCO 4.152 %, NYIS 5.065 %) sit where the
  ceiling put a model that knows only what is known at D−1 10:00 (section 7, row A). Nothing in the features tells the
  model what D's weather will be, which is what moves daily demand. The remedy is not a better model but more data: a
  weather forecast for D, or demand of D−1 (section 11).

## 7. The ceiling
**Question.** How low can the error go with the data we store, and what is the missing information worth?

**Method** (`src/ceiling.py`; `train_model.py` runs it and writes the numbers into the card, field `ceiling`). We train the same model four times and each time give it more information. Rungs B, C
and D are leaks on purpose: they measure a ceiling and are never candidate models. Three 12-month blocks are scored
(2022-10-01 to 2025-09-30, about 1,090 days per region), each by a model trained only on earlier days. The final test set
is not read. The error is the MAPE of the daily mean demand, and every row is scored on the same days.

| Information | CISO | ERCO | NYIS |
|---|---|---|---|
| Persistence (D−7) | 5.70 % | 7.83 % | 7.29 % |
| **A** Known at D−1 10:00 (the features of `training_day`) | 3.43 % | 4.93 % | 4.78 % |
| **B** A + demand of D−1 | 2.20 % | 3.08 % | 3.22 % |
| **C** A + observed weather of D (a perfect weather forecast) | 2.98 % | 3.25 % | 3.18 % |
| **D** A + both | 1.98 % | 2.61 % | 2.47 % |
| EIA day-ahead | 4.24 % | 1.78 % | 2.40 % |
| EIA, constant offset removed (one offset, fitted on all earlier days) | 3.72 % | 1.75 % | 1.40 % |
| EIA, recent offset removed (median of the last 28 valid days, up to D−2) | 1.70 % | 1.74 % | 1.34 % |

Rows A–D are a linear model (ridge). Gradient-boosted trees on the same rungs differ by at most 0.18 points, so the
picture does not depend on the model family.

**What it says.**

- **ERCO and NYIS: the ceiling is set by the information, not by the model.** With what is known at D−1 10:00 the error is
  about 4.8–4.9 %, two to three times EIA's. Even with yesterday's demand and a perfect weather forecast (row D) our data
  does not get below EIA. We do not expect any model on these features to beat EIA in these two regions.
- **CISO: the published forecast can be beaten, but only because it drifts.** Row A is below EIA (3.43 % against 4.24 %).
  But EIA's CISO forecast has become more and more too low: on average 0.52 % in the first half of 2021, 4.95 % in the
  first half of 2024 and 6.45 % in the
  first half of 2025. Multiplying it by its
  recent offset, which needs no weather and no model, gives 1.70 %, better than row A and even than row D. We do not know
  why the forecast drifts.
- **The fair opponent is EIA with its recent offset removed.** It uses only days known at the prediction time, and it is
  better than row D in all three regions. A model that beats only the published forecast in CISO has corrected an offset;
  it has not shown that weather helps.
- **What the missing information is worth.** A perfect weather forecast would lower the error by 1.7 points in ERCO, 1.6 in
  NYIS and 0.5 in CISO. Yesterday's demand would lower it by 1.9, 1.6 and 1.2 points.
- **Part of EIA's error in NYIS is an offset too.** Removing it lowers EIA's error from 2.40 % to 1.34 %, which agrees with
  the bias found in M4. That offset is stable, so one fixed number (1.40 %) does almost as well.

**How to read section 8 against it.** A model close to row A has used what the features contain; more tuning will not
close the gap to EIA in ERCO and NYIS. In CISO a win over the published forecast must be read next to the offset-corrected
one. A model clearly below row A on the test set should first be checked for a leak.

**Limits.** This is an estimate, not a proof. The settings were fixed, not tuned, and each region has one weather point.
Row D is the ceiling of *our data*, not of the problem: EIA's offset-corrected errors show that lower is possible.
Row C uses observed weather, so a real weather forecast would help less.

**Hourly and daily errors are not the same number.** M4 reported EIA's error hour by hour. Our target is a daily mean, where
errors inside a day partly cancel. On the days scored here EIA's error is 6.61 % hour by hour but 4.24 % for the daily mean
in CISO (ERCO 2.45 % and 1.78 %, NYIS 2.63 % and 2.40 %). The model must be compared with the daily number.

## 8. Results

Final test set: 2025-10-01 … 2026-12-22, 1,325 region-days (CISO 445, ERCO 442, NYIS 438). Every forecast is scored on
the same days with the same metric. Source: the model card, pipeline run `cf40211f`.

| Forecast | All regions, MAPE % | CISO | ERCO | NYIS | Bias, all regions (%) |
|---|---|---|---|---|---|
| **Ridge (with guard): our model** | **4.230** | 3.485 | 4.152 | 5.065 | −0.211 |
| Ridge (no guard) | 4.215 | 3.490 | 4.152 | 5.014 | −0.162 |
| Level | 9.983 | 6.566 | 16.551 | 6.826 | −6.963 |
| Persistence (D−7) | 6.820 | 6.214 | 6.725 | 7.532 | +0.527 |
| EIA day-ahead (published) | 4.135 | 8.672 | 1.365 | 2.322 | −3.403 |
| EIA, constant offset removed | 3.324 | 7.187 | 1.328 | 1.412 | −2.244 |
| **EIA, recent offset removed: best baseline** | **1.634** | 2.182 | 1.311 | 1.403 | +0.019 |

**Answer to the project question: no.** With the data we store, weather and calendar features do not give a better
day-ahead forecast than EIA's.

- **Against the best baseline the model loses in every region.** EIA's forecast with its recent offset removed has an error
  of 1.63 %, ours 4.23 %.
- **Against the published forecast it wins only in CISO** (3.49 % against 8.67 %). That is the drift described in section 7:
  removing the recent offset, with no weather and no model, already gives 2.18 %. The win does not show that weather helps.
  The pooled figures of the two forecasts (4.23 % and 4.14 %) look equal only because CISO hides ERCO and NYIS, where EIA is
  clearly better.
- **The model did learn something.** It beats both simple baselines in every region. The level baseline is worst in ERCO
  (16.55 %): it is an average over the training years and cannot follow a change in the level of demand.
- **Against the ceiling (section 7, row A).** CISO (3.49 % against 3.43 %) and NYIS (5.07 % against 4.78 %) are close to it.
  ERCO is lower (4.15 % against 4.93 %), so we checked for a leak. The STOP checks passed in this run, and the forecasts
  that do not use our model improved in ERCO too: persistence from 7.83 % to 6.73 %, EIA from 1.78 % to 1.37 %. This points
  to an easier test period, not to a leak.
- **Bias.** The model under-forecasts by 0.21 % on average, so it does not lean strongly to the expensive side (section 1).
- **Guard.** It made the pooled error slightly worse (4.230 % against 4.215 %). We still report the guarded model as our
  result: dropping the guard now would be a choice made on the test set.

## 9. Uncertainty

| Paired difference in MAPE, final test set | Difference (points) | 95 % interval |
|---|---|---|
| Model − best baseline (EIA, recent offset removed) | **+2.60** | [+2.26, +2.95] |
| Model − level baseline | **−5.75** | [−6.65, −4.88] |

**Reading.** Neither interval contains zero. The model is worse than the best baseline by about 2.3 to 3.0 points, and better
than the level baseline by about 4.9 to 6.7 points. Neither result is likely to come from a lucky choice of days.

**Method.** A paired bootstrap: both forecasts are scored on the same days, and we resample the difference 10,000 times
(seed 10). The unit that is resampled is a whole region-week (195 of them), not a single day, because demand moves in
multi-day weather spells and neighbouring days are not independent. Resampling single days would make the interval too narrow.

**Choice of the best baseline.** It is the baseline with the lowest test error. That choice can only favour the baseline, not
our model, and the same baseline was also the best on the training rows (section 6) and in the ceiling study (section 7).

**Limits.** The three regions of the same week are treated as independent, although one weather system can reach more than
one region. The interval covers which weeks fell into the test set. It does not cover refitting the model or a future change
in EIA's forecast. The card has no interval for the model against the *published* EIA forecast, so we do not call the pooled
gap of 0.1 points a win for either side.

## 10. The model card

Card: [`models/ridge_day_ahead.json`](../models/ridge_day_ahead.json) · model:
[`models/ridge_day_ahead.joblib`](../models/ridge_day_ahead.joblib) (one scikit-learn Pipeline per region). Both are written by
`src/train_model.py`, the last step of `run_pipeline.py`, on every run.

| Field | Value |
|---|---|
| `built_from_run_id` | `cf40211f` (the same id is in `data/pipeline_log.db`, table `pipeline_run`) |
| `target` | mean hourly trusted demand of local day D, MWh |
| `unit` | one region × one local calendar day |
| `prediction_time` | D−1 at 10:00 local; horizon: the whole of day D |
| `training_window` | 2019-01-08 … 2025-09-30 (7,365 rows) |
| `test_window` | 2025-10-01 … 2026-12-22 (1,325 rows) |
| `settings` | α: CISO 10, ERCO 100, NYIS 10, chosen on three rolling 12-month folds inside the training days |
| `metrics` | MAPE 4.230 % (model with guard), 1.634 % (best baseline) |
| `uncertainty` | +2.60 points [+2.26, +2.95] against the best baseline |
| `ceiling` | row A (what is known at D−1 10:00): CISO 3.43 %, ERCO 4.93 %, NYIS 4.78 % (section 7) |
| `guard` | 5 of 1,325 test rows fell back to the level baseline |

**Intended use.** A measured answer to the project question, and a reference for later models. **Not intended** as a
replacement for EIA's forecast in planning.

**Known limits** (from the card). No weather forecast: the model knows the weather only up to D−2 and cannot see a heat wave
or a cold snap coming. The lags use EIA's values as revised, not as first published. One weather point stands for a whole region.

**Reproduce.** `python src/run_pipeline.py --skip-ingest` on the submitted raw data. Ridge has no randomness and the bootstrap
seed is fixed, so the same data gives the same numbers; only the run id changes.

## 11. What would change the answer

1. **A different question (what we would do first).** Even with yesterday's demand and a perfect weather forecast, our data
   stays behind EIA with its recent offset removed (section 7, row D: CISO 1.98 % against 1.70 %, ERCO 2.61 % against 1.74 %,
   NYIS 2.47 % against 1.34 %). So we would stop competing with EIA and correct it: keep EIA's forecast, remove its recent
   offset, and ask whether weather explains the error that is left. This needs no new source to start, and it is closer to
   what an operator would use.
2. **A weather forecast for D, as issued before D−1 10:00.** This is the information the model misses most directly. A perfect
   one would lower the error by 1.7 points in ERCO, 1.6 in NYIS and 0.5 in CISO (row C); a real one would give less. We store
   only observed weather, so we would have to collect archived forecasts together with their issue time.
3. **Demand of D−1.** It would lower the error by 1.9 points in ERCO, 1.6 in NYIS and 1.2 in CISO (row B). At 10:00 that day is
   still running, so it needs a later prediction time, or a feature built only from the hours that have already arrived.
4. **More weather points per region.** One city stands for a whole region. We expect this to matter most in CISO, where one
   coastal city captures the response to heat only partly (M4). We did not measure it.

**What would not change it:** more years of the same columns, or a more complex model. The training error is not below the
test error, the penalty barely matters (section 6), and boosted trees were no better on the same features (section 7).
