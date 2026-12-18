import unittest

import numpy as np
import pandas as pd

from research.disruption import score, study


def candles(low):
    return pd.DataFrame(dict(date=pd.bdate_range("2020-01-01", periods=len(low)),
                             low=low, high=low+3, open=low+1, close=low+2, volume=1))


class StudyTests(unittest.TestCase):
    def test_frozen_reference_ties_and_reset(self):
        rows = score(candles(np.array([10, 11, 10, 9, 8, 7, 6, 5, 5, 6, 7, 8, 9, 8])))
        self.assertEqual(rows.m.tolist(), [0, 1, 2, 3, 4, 5, 0])
        self.assertEqual(rows.k.tolist(), [6]*6 + [2])
        expected = np.cumprod(np.arange(2, 7) / np.arange(9, 14))
        np.testing.assert_allclose(rows.probability.iloc[1:6], expected)
        np.testing.assert_allclose(rows.surprise.iloc[1:6], -np.log(expected))

    def test_future_prices_only_change_outcomes(self):
        bars = candles(np.tile([10, 9, 8, 9], 30))
        split = bars.date.iloc[80]
        before = study(bars, split, neighbors=3, horizons=(1,))
        self.assertEqual(before.iloc[0].date, split)
        self.assertAlmostEqual(before.iloc[0].forward, 11/10 - 1)
        bars.loc[81, "close"] = 10
        after = study(bars, split, neighbors=3, horizons=(1,))
        self.assertEqual(after.iloc[0].forward, 0)
        pd.testing.assert_series_equal(before.iloc[0].drop(["forward", "excess"]),
                                       after.iloc[0].drop(["forward", "excess"]))

    def test_reject_unsorted(self):
        with self.assertRaises(ValueError):
            study(candles(np.arange(10)+1).iloc[::-1], "2020-01-05")
