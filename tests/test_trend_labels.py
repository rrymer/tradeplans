import unittest

import pandas as pd

from tradeplans.analytics import trend_higher_high, trend_lower_low


class TrendTests(unittest.TestCase):
    def setUp(self):
        self.bars = pd.DataFrame({
            "high": [10, 11, 12, 13, 13],
            "low": [6, 5, 4, 3, 2],
            "close": [8, 9, 11, 12.5, 2.5],
        })

    def test_outside_bars_ties_and_closes(self):
        before = self.bars.copy()
        hi = trend_higher_high(self.bars, 2)
        lo = trend_lower_low(self.bars, 2)
        for result in (hi, lo):
            self.assertTrue(result.iloc[:2].isna().all().all())
        self.assertEqual(hi.has_new_high.iloc[2:].tolist(), [True, True, False])
        self.assertEqual(hi.closed_new_high.iloc[2:].tolist(), [False, True, False])
        self.assertEqual(lo.has_new_low.iloc[2:].tolist(), [True, True, True])
        self.assertEqual(lo.closed_new_low.iloc[2:].tolist(), [False, False, True])
        pd.testing.assert_frame_equal(before, self.bars)

    def test_old_extreme_expires(self):
        bars = self.bars.assign(high=[20, 11, 12, 13, 13])
        self.assertEqual(trend_higher_high(bars, 2).has_new_high.iloc[2:4].tolist(),
                         [False, True])
        self.assertTrue(trend_higher_high(bars, 1).has_new_high.iloc[2])

    def test_panel_order_and_no_future_data(self):
        a = self.bars.assign(symbol="A", bar_start=self.bars.index)
        b = a.assign(symbol="B", high=100, low=1)
        panel = pd.concat([a, b]).iloc[::-1]
        for func in (trend_higher_high, trend_lower_low):
            out = func(panel, 2)
            self.assertTrue(out.index.equals(panel.index))
            pd.testing.assert_frame_equal(out.iloc[5:].iloc[::-1], func(a, 2))
            self.assertFalse(out.iloc[:3].any().any())
            pd.testing.assert_frame_equal(func(a.iloc[:4], 2), func(a, 2).iloc[:4])

    def test_missing_and_invalid(self):
        bars = self.bars.astype(float)
        bars.loc[1, "high"] = float("nan")
        bars.loc[4, "close"] = float("nan")
        out = trend_higher_high(bars, 2)
        self.assertTrue(out.iloc[:4].isna().all().all())
        self.assertTrue(pd.isna(out.closed_new_high.iloc[4]))
        self.assertFalse(out.has_new_high.iloc[4])
        for window in (0, True, 1.2, -1):
            with self.assertRaises(ValueError):
                trend_lower_low(bars, window)
        with self.assertRaises(ValueError):
            trend_higher_high(self.bars.assign(bar_start=1), 1)
