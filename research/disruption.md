# Does a break in lower lows predict returns?

Run from the repository root with one symbol per CSV. Supply ascending unique
daily date,open,high,low,close,volume rows with consistent point-in-time
adjustments. Check missing sessions and splits upstream.

```sh
uv run python -m unittest research.test_disruption
uv run python research/disruption.py daily.csv --split 2020-01-01 > events.csv
uv run python research/disruption.py daily.csv --split 2020-01-01 --summary
```

Choose the first holdout date before inspecting results. Each lower low with
seven completed comparisons freezes a Beta(1+k,1+7-k) reference. A streak
already underway at warmup is skipped. Each subsequent equal or higher low
adds log(1+alpha_posterior/(beta_posterior+m-1)) to surprisal until reset.
Probability is the joint predictive probability of the streak. Change the
defaults with --window, --alpha and --beta.

Each eligible holdout close produces one row per complete horizon. Returns
are decimal, gross, from next open through the close 1/3/5/10/20 sessions
after observation. Control is the mean of the nearest 20 historical non-lower-low
observations (--neighbors), using Euclidean distance on reference drawdown
from the recent closing peak and daily log-return volatility, standardized
within the eligible pool. Control outcomes end before both the split and
the current reference date. Rows with insufficient matches are omitted.

Quartile 4 is the highest surprisal by historical empirical percentile.
Ties use the upper rank and can leave empty groups. Compare mean excess
across quartiles within each horizon. Repeated streaks, overlapping returns
and reused controls invalidate independent-sample significance tests.
Longer streaks mechanically score higher. Next compare against streak length
alone, add momentum controls, inspect match distances and use time-block
uncertainty estimates across a survivorship-aware universe.

This offline study has no broker dependency. Only after validation should
a separate strategy builder write declarative TradePlans YAML for preview.
Position sizing requires instrument-specific executable returns and costs.
