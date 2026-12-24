import unittest

import pandas as pd

from tradeplans.analytics import (
    trend_higher_close, trend_higher_high, trend_lower_close, trend_lower_low,
)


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


class CloseTrendTests(unittest.TestCase):
    def test_directions_ties_and_missing(self):
        bars = pd.DataFrame({"close": [100., 101., 101., 99., float("nan"), 102., 103.]})
        before = bars.copy()
        for func, name, expected in (
            (trend_higher_close, "has_higher_close", [pd.NA, True, False, False, pd.NA, pd.NA, True]),
            (trend_lower_close, "has_lower_close", [pd.NA, False, False, True, pd.NA, pd.NA, False]),
        ):
            result = func(bars)
            reference = pd.DataFrame({name: pd.array(expected, dtype="boolean")})
            pd.testing.assert_frame_equal(result, reference)
            pd.testing.assert_frame_equal(func(bars.iloc[:-1]), result.iloc[:-1])
        pd.testing.assert_frame_equal(bars, before)

    def test_panel_order_and_symbol_boundaries(self):
        dates = pd.date_range("2026-01-01", periods=3)
        a = pd.DataFrame({"symbol": "A", "close": [100, 101, 99], "bar_start": dates})
        b = pd.DataFrame({"symbol": "B", "close": [20, 19, 21], "bar_start": dates})
        panel = pd.concat([a, b]).iloc[[4, 2, 0, 5, 1, 3]]
        for func in (trend_higher_close, trend_lower_close):
            expected = pd.concat([func(a), func(b)]).iloc[[4, 2, 0, 5, 1, 3]]
            pd.testing.assert_frame_equal(func(panel), expected)

    def test_timestamps_and_invalid_inputs(self):
        bars = pd.DataFrame({"close": [102, 100, 101]},
                            index=pd.to_datetime(["2026-01-03", "2026-01-01", "2026-01-02"]))
        expected = pd.Series([True, pd.NA, True], index=bars.index,
                             name="has_higher_close", dtype="boolean")
        pd.testing.assert_series_equal(trend_higher_close(bars).has_higher_close, expected)
        for func in (trend_higher_close, trend_lower_close):
            with self.assertRaises(ValueError):
                func(bars.assign(bar_start=1))
            with self.assertRaises(ValueError):
                func(pd.DataFrame({"open": [100]}))
            with self.assertRaises(ValueError):
                func(pd.DataFrame({"close": [100, float("inf")]}))
            with self.assertRaises(TypeError):
                func(pd.DataFrame({"close": ["100", "101"]}))
