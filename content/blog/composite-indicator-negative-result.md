---
title: A composite indicator did not beat simple baselines: a pre-registered negative result
slug: composite-indicator-negative-result
date: 2026-12-07
author:
summary: We tested a composite indicator built from rolling-window statistics as a forecaster and event detector. It was checked against cheap conventional methods on public data. It did not add useful forecasting information, and as an event detector it was significantly worse than a simple autoregressive residual. We publish this so the result isn't lost to the file drawer.
---

# A composite indicator did not beat simple baselines: a pre-registered negative result
*December 7, 2026.*

## Summary
We tested a composite indicator built from rolling-window statistics as a forecaster and event detector. It was checked against cheap conventional methods on public data. It did not add useful forecasting information, and as an event detector it was significantly worse than a simple autoregressive residual. We publish this so the result isn't lost to the file drawer.

## What was tested
- **The indicator.** A weighted composite of standard rolling-window statistics. Its construction is withheld; its components are published prior art.
- **Comparators.** Fixed threshold, persistence, historical mean, EWMA, CUSUM, AR(p) chosen by BIC, a runtime-verification band rule, and an L2-logistic model on all comparator features. For volatility: HAR-RV. Gradient boosting was not run (tooling constraint), and that can only make the comparison easier for the indicator.

## Results
1. **Volatility forecasting, 7 crypto pairs, daily, ~4 years of public exchange data.** Granger tests: 0 of 7 significant after Bonferroni correction (4 of 7 at an uncorrected 5%). Walk-forward out-of-sample R² gain ≈ +0.3% for the scalar indicator and −2.4% for its components. Indicator-only directional accuracy was 54.3%, against 71.0% for HAR-RV. Mean in-sample ΔR² was +0.005. At the effect size seen in an earlier internal run (ΔR² ≈ 0.0003), 80% power would need ≈ 50,000 observations per asset.
2. **Calibration.** Used directly as a probability, the indicator had negative Brier skill in 14 of 14 cells. After recalibration on training data it was ≈ 0 to +0.02. The "worse than climatology" result was a calibration artefact; there was no real skill either way.
3. **Event detection, pre-registered, Numenta Anomaly Benchmark** (realAWSCloudwatch + realKnownCause, 24 series, 48 labelled test events; thresholds fixed on the first 15% to give a 2% alert rate there):
   - Best baseline, AR(p) residual: recall 0.938.
   - The indicator: recall 0.833, i.e. −10.4 points (95% moving-block bootstrap CI −21.2 to −1.9).
   - A logistic "vector" variant: 0.771, i.e. −16.7 points (CI −28.6 to −6.0).
   - Holm-adjusted p = 1 for every variant. Expected-loss difference was negative at every cost ratio from 1:1 to 100:1.
   - Leakage controls passed: a future-perturbation check, a canary feature, and shuffled labels (AUC 0.52).
4. **Synthetic sanity checks.** Planted effects of ΔR² ≥ 0.01 were detected in 7 of 7 assets, and null data gave the nominal false-positive rate. The pipeline works; the indicator simply carries no incremental signal.
5. **Leakage hypothesis rejected.** Centered (non-causal) windows did *not* inflate event AUC (0.42 centered vs 0.50 causal), so earlier optimistic results weren't explained by that leak.

## Random-alert sensitivity
An alert chosen independently of anomaly times can still land in a labeled event window by chance. That depends on the number of eligible alert times, the window widths and the alert budget. A fair comparison would give random alerts the same test windows, eligible times and budget as the tested detectors. A matched random-alert result was not verified for this analysis, so we do not claim it matched the baseline.

## What this does and does not show
It shows that, on these domains and periods, the composite adds nothing over cheap baselines, and that its components are known statistics. It does not rule out value as a descriptive dashboard summary, which we did not test against users. Two further pre-registered domains (prospective hourly crypto and river-gauge data, Dec 2026 to Jun 2027) are still running. For the composite to pass overall, it would have to beat baselines in both.

## Reproducibility
All data are public (exchange candles API; NAB on GitHub). The analysis used Python with numpy/pandas/scipy. The scripts for the volatility analysis were not all hashed before the data were fetched. The pre-registration described here refers to the NAB event-detection test, not to a pre-fetch commitment covering the volatility analysis.

## Disclosure
We built the indicator; this is a self-audit.
