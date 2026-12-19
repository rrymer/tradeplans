# Time series normalization

Implementation plan for issue #84.

- Expose chronological open-to-close and previous-close-to-open simple returns from ordered OHLC data, retaining gaps and distinguishing return types. The initial between-candle return is unavailable.
- Expose rolling z-score normalization with an observation-count window, independent of elapsed time. No future data may enter the calculation.
- Specify output indexing, current-observation inclusion, standard deviation convention, warm-up, missing values and zero-variance behavior before implementation.
- Add unittest coverage and notebook-friendly usage examples.

This document records the initial scope only; implementation is pending. HMMs, backtesting and gap removal are out of scope.
