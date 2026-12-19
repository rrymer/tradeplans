import unittest

import pandas as pd

from tradeplans.analytics import trend_higher_high, trend_lower_low


class TrendTests(unittest.TestCase):
    def setUp(self):
        self.bars = pd.DataFrame(
            {"high": [12, 13, 14, 14, 13, 12, 14],
             "low": [8, 7, 6, 6, 7, 8, 6],
             "close": [10, 12, 14, 6, 10, 10, 6]},
            index=pd.Index([1, 3, 4, 7, 8, 9, 11], name="bar"),
        )

    def test_one_bar_outside_candle_and_ties(self):
        original = self.bars.copy()
        result = trend_higher_high(self.bars).join(trend_lower_low(self.bars))
        expected = pd.DataFrame({
            "has_new_high": [None, True, True, False, False, False, True],
            "closed_new_high": [None, False, True, False, False, False, False],
            "has_new_low": [None, True, True, False, False, False, True],
            "closed_new_low": [None, False, False, False, False, False, True],
        }, index=self.bars.index, dtype="boolean")
        pd.testing.assert_frame_equal(result, expected)
        pd.testing.assert_frame_equal(self.bars, original)

    def test_expiring_extremes(self):
        for fn in (trend_higher_high, trend_lower_low):
            result = fn(self.bars, window=2)
            self.assertTrue(result.iloc[:2].isna().all().all())
            self.assertTrue(result.iloc[-1, 0])
            self.assertFalse(fn(self.bars, window=3).iloc[-1, 0])
            self.assertTrue(fn(self.bars, window=9).isna().all().all())
            pd.testing.assert_frame_equal(fn(self.bars.iloc[:5], 2), result.iloc[:5])

    def test_missing_prices(self):
        self.bars.loc[3, "close"] = None
        self.bars.loc[4, "high"] = None
        result = trend_higher_high(self.bars)
        self.assertTrue(result.loc[3, "has_new_high"])
        self.assertTrue(pd.isna(result.loc[3, "closed_new_high"]))
        self.assertTrue(result.loc[7].isna().all())
        self.assertFalse(result.loc[8].isna().any())

    def test_invalid_inputs(self):
        for window in (False, True, 0, -1, 1.5):
            with self.assertRaises(ValueError):
                trend_lower_low(self.bars, window)
        with self.assertRaises(ValueError):
            trend_higher_high(self.bars.iloc[::-1])
        with self.assertRaises(TypeError):
            trend_lower_low(self.bars.astype(str))
