import unittest
import numpy as np
import pandas as pd
from tradeplans.analytics import daily_sma_distances, expanding_volume_profile


class PriceContextTests(unittest.TestCase):
    def test_prior_volume_profile(self):
        bars = pd.DataFrame(dict(symbol="A", high=[100., 102., 100., 104.],
                                 low=[100., 102., 100., 104.],
                                 close=[100., 102., 100., 104.], volume=[10., 30., 100., 1.]))
        result = expanding_volume_profile(bars, bin_bps=200, min_periods=2)
        self.assertTrue(result.iloc[:2].isna().all().all())
        self.assertAlmostEqual(result.profile_volume_share.iloc[2], .25)
        self.assertAlmostEqual(result.profile_percentile.iloc[2], .125)
        self.assertAlmostEqual(result.profile_z.iloc[2], -1 / np.sqrt(2))
        self.assertAlmostEqual(result.profile_percentile.iloc[3], 1)
        pd.testing.assert_frame_equal(result.iloc[:3], expanding_volume_profile(bars.iloc[:3], bin_bps=200, min_periods=2))
        scaled = bars.assign(volume=bars.volume * 10)
        pd.testing.assert_frame_equal(result, expanding_volume_profile(scaled, bin_bps=200, min_periods=2))
        other = bars.assign(symbol="B", volume=bars.volume * 123)
        combined = pd.concat([bars, other], ignore_index=True)
        pd.testing.assert_frame_equal(result, expanding_volume_profile(combined, bin_bps=200, min_periods=2).iloc[:4])

    def test_daily_sma_prefix_and_distance(self):
        daily = pd.DataFrame({"symbol":"A", "session_date":pd.date_range("2024-01-01", periods=8),
                              "close":[10., 11., 12., 14., 13., 15., 20., 30.]})
        bars = pd.DataFrame({"symbol":"A", "bar_start":pd.to_datetime(["2024-01-07 15:00", "2024-01-06 15:00"], utc=True),
                             "close":[16., 14.]}, index=[9, 7])
        r = daily_sma_distances(bars, daily, [2], correction="none")
        self.assertEqual(r.sma_2.iloc[0], 14.)
        self.assertAlmostEqual(r.sma_2_return.iloc[0], 16/14-1)
        previous_distances = np.array([13/13-1, 15/13.5-1])
        self.assertAlmostEqual(r.sma_2_z.iloc[0], (16/14-1-previous_distances.mean())/previous_distances.std(ddof=1))
        pd.testing.assert_frame_equal(r, daily_sma_distances(bars, daily.iloc[:6], [2], correction="none"))
        self.assertTrue(daily_sma_distances(bars.assign(symbol="B"), daily, [2]).isna().all().all())
        self.assertTrue(np.isnan(daily_sma_distances(bars, daily.assign(close=np.nan), [2]).sma_2.iloc[0]))

    def test_invalid_inputs(self):
        with self.assertRaises(ValueError):
            expanding_volume_profile(pd.DataFrame(), bin_bps=0)
        with self.assertRaises(ValueError):
            daily_sma_distances(pd.DataFrame(), pd.DataFrame(), [1])


if __name__ == "__main__":
    unittest.main()
