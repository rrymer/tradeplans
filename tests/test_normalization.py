import itertools
import math
import unittest

import numpy as np
import pandas as pd

from tradeplans.analytics import returns, zscore


class ReturnTests(unittest.TestCase):
    def setUp(self):
        self.data = pd.DataFrame(
            {"open": [100, 80, 106, 97], "close": [110, 100, 95, 98],
             "high": [115, 105, 108, 99], "low": [98, 78, 91, 90]},
            index=pd.Index([1, 4, 6, 15], name="bar"),
        )

    def test_interleaving_and_reconstruction(self):
        original = self.data.copy()
        both = returns(self.data)
        self.assertEqual(both.index.tolist(), [1, 1, 4, 4, 6, 6, 15, 15])
        self.assertEqual(both.kind.tolist(), ["between", "within"] * 4)
        self.assertTrue(math.isnan(both["return"].iloc[0]))
        for kind in ("between", "within"):
            pd.testing.assert_frame_equal(both[both.kind == kind], returns(self.data, mode=kind))
        gap, body = (both["return"].iloc[i::2] for i in (0, 1))
        np.testing.assert_allclose(gap + body, returns(self.data, mode="close_to_close")["return"])
        path = 100 * np.exp(both["return"].iloc[1:].cumsum())
        np.testing.assert_allclose(path, [110, 80, 100, 106, 95, 97, 98])
        pd.testing.assert_frame_equal(self.data, original)

    def test_simple_compounding(self):
        r = returns(self.data, method="simple")["return"]
        self.assertAlmostEqual((1 + r.iloc[2]) * (1 + r.iloc[3]), 100 / 110)

    def test_endpoints(self):
        for a, b, lag in itertools.product(self.data, self.data, (0, 1)):
            with self.subTest(start=a, end=b, lag=lag):
                out = returns(self.data, start=a, end=b, lag=lag)
                self.assertAlmostEqual(out["return"].iloc[1],
                                       math.log(self.data[b].iloc[1] / self.data[a].iloc[1-lag]))
                self.assertEqual(out.phase.iloc[1],
                                 "open" if b == "open" and (lag or a == "open") else "close")
                self.assertEqual(tuple(out.iloc[1][["start", "end", "lag"]]), (a, b, lag))

    def test_availability_and_terminal(self):
        data = self.data.assign(open_time=[1, 4, 6, 15], close_time=[2, 6, 7, 16])
        self.assertEqual(returns(data).available_at.tolist(), [1, 2, 4, 6, 6, 7, 15, 16])
        strict = returns(data, mode="open_to_open")
        self.assertEqual(strict.available_at.tolist(), [1, 4, 6, 15])
        np.testing.assert_allclose(strict["return"], [np.nan, math.log(.8),
                                                      math.log(106/80), math.log(97/106)])
        out = returns(data, mode="open_to_open", terminal="close")
        pd.testing.assert_frame_equal(out.iloc[:-1], strict)
        self.assertEqual(out.kind.iloc[-1], "terminal")
        self.assertEqual(out.available_at.iloc[-1], 16)
        self.assertAlmostEqual(out["return"].iloc[-1], math.log(98/97))
        data.loc[4, "open_time"] = 1
        with self.assertRaises(ValueError):
            returns(data)

    def test_missing_no_bridging(self):
        data = self.data.astype(float)
        data.loc[4, "close"] = np.nan
        self.assertEqual(returns(data)["return"].isna().tolist(),
                         [True, False, False, True, True, False, False, False])
        self.assertTrue(returns(data.head(0)).empty)

    def test_invalid_inputs(self):
        for options in (dict(start="bid", end="close"), dict(mode="bad"),
                        dict(start="open", end="low", lag=-1), dict(terminal="close"),
                        dict(method="bad"), dict(mode="both", start="open", end="low")):
            with self.assertRaises(ValueError):
                returns(self.data, **options)
        for data in (self.data.iloc[::-1], self.data.drop(columns="close"),
                     self.data.assign(open=0), self.data.assign(close=np.inf),
                     self.data.assign(datetime=[1, 3, 2, 4])):
            with self.assertRaises(ValueError):
                returns(data)

    def test_no_future_leakage(self):
        for mode in ("both", "open_to_open", "close_to_close"):
            full = returns(self.data, mode=mode)
            prefix = returns(self.data.iloc[:-1], mode=mode)
            pd.testing.assert_frame_equal(full.iloc[:len(prefix)], prefix)
            pd.testing.assert_series_equal(zscore(full["return"], 2).iloc[:len(prefix)],
                                           zscore(prefix["return"], 2))

    def test_independent_scaling(self):
        out = returns(self.data)
        scores = out.groupby("kind")["return"].transform(zscore, window=2)
        self.assertEqual(scores.notna().tolist(), [False]*5 + [True]*3)
        for kind in ("between", "within"):
            pd.testing.assert_series_equal(scores[out.kind == kind],
                                           zscore(returns(self.data, mode=kind)["return"], 2))


class ZScoreTests(unittest.TestCase):
    def test_preceding_sample_window(self):
        x = pd.Series([1, 3, 12, 9], index=[1, 4, 7, 99], name="x")
        expected = pd.Series([np.nan, np.nan, 10/math.sqrt(2), 1.5/math.sqrt(40.5)],
                             index=x.index, name=x.name)
        pd.testing.assert_series_equal(zscore(x, 2), expected)

    def test_constant_and_missing_windows(self):
        x = pd.Series([1, 1, 3, pd.NA, 2, 4, 5], dtype="Float64")
        np.testing.assert_allclose(zscore(x, 2), [np.nan]*6 + [math.sqrt(2)])

    def test_invalid_windows(self):
        for window in (True, 1, 0, -1, 2.5, "2d"):
            with self.assertRaises(ValueError):
                zscore(pd.Series([1, 2]), window)

    def test_backfill_parameters_only(self):
        x = pd.Series([1, 2, 3, 10, 5], index=[1, 1, 2, 2, 3], name="r")
        scores = zscore(x, 3, warmup="backfill")
        np.testing.assert_allclose(scores.iloc[:4], [-1, 0, 1, 8])
        pd.testing.assert_series_equal(scores.iloc[3:], zscore(x, 3).iloc[3:])
        pd.testing.assert_series_equal(zscore(x.iloc[:3], 3, warmup="backfill"), scores.iloc[:3])

    def test_no_backfill_across_invalid_windows(self):
        for data in ([1, 2], [1, np.nan, 3, 4, 5, 6], [2, 2, 2, 3, 4]):
            x = pd.Series(data)
            pd.testing.assert_series_equal(zscore(x, 3, warmup="backfill"), zscore(x, 3))
        x = pd.Series([1, 2, 3, np.nan, 4, 5, 6, 7])
        pd.testing.assert_series_equal(zscore(x, 3, warmup="backfill").iloc[3:],
                                       zscore(x, 3).iloc[3:])

    def test_expanding_uses_only_prior_rows(self):
        x = pd.Series([1, 3, 12, 9, 10])
        scores = zscore(x, 4, warmup="expanding")
        self.assertTrue(scores.iloc[:2].isna().all())
        for i in range(2, len(x)):
            self.assertAlmostEqual(scores.iloc[i], (x[i] - x[:i].mean()) / x[:i].std())
        x.iloc[1] = np.nan
        self.assertTrue(zscore(x, 4, warmup="expanding").isna().all())
        with self.assertRaises(ValueError):
            zscore(x, 4, warmup="fill")


class CenteredScoreTests(unittest.TestCase):
    def test_centered_against_explicit_slices(self):
        values = pd.Series([1., 4., 2., 8., 3., 6., 9.], index=[1, 1, 3, 4, 6, 6, 7], name="r")
        for n in (0, 1, 3, 5, 7):
            x = values.iloc[:n]
            for width in (2, 4, 5, 7, 9):
                for policy in ("nan", "backfill", "expanding"):
                    with self.subTest(n=n, window=width, policy=policy):
                        expected = x.copy() * np.nan
                        for i in range(n):
                            start = i - width // 2
                            if policy == "backfill" and width <= n:
                                start = min(max(start, 0), n - width)
                            sample = x.iloc[max(0, start):start + width]
                            if len(sample) == width or (policy == "expanding" and len(sample) >= 2):
                                expected.iloc[i] = (x.iloc[i] - sample.mean()) / sample.std()
                        actual = zscore(x, width, center=True, warmup=policy)
                        pd.testing.assert_series_equal(actual, expected)

    def test_invalid_references_stay_missing(self):
        x = pd.Series([1., 1., 1., 3., np.nan, 4., 8.])
        for policy in ("backfill", "expanding"):
            z = zscore(x, 3, center=True, warmup=policy)
            self.assertTrue(z.iloc[[0, 1, 3, 4, 5]].isna().all())
            self.assertTrue(np.isfinite(z.iloc[2]))
        self.assertTrue(np.isnan(zscore(x, 3, center=True, warmup="backfill").iloc[-1]))
        with self.assertRaises(TypeError):
            zscore(x, 3, center="False")

    def test_centered_grouped_even_window(self):
        x = pd.Series(np.tile(np.arange(75.), 2))
        z = x.groupby(x.index // 75).transform(zscore, window=60, center=True, warmup="expanding")
        self.assertAlmostEqual(z.iloc[75], -14.5 / x.iloc[:30].std())
        self.assertAlmostEqual(z.iloc[74], 15 / x.iloc[:31].std())
        self.assertAlmostEqual(z.iloc[30], 0.5 / x.iloc[:60].std())


class VolumeTests(unittest.TestCase):
    def setUp(self):
        from tradeplans.analytics import normalize_volume
        self.normalize = normalize_volume
        days = pd.bdate_range("2026-03-05 09:30", periods=6, tz="America/New_York")
        self.bars = pd.DataFrame([
            (symbol, (day + pd.Timedelta(minutes=minute)).tz_convert("UTC"),
             np.exp(i * sign + minute))
            for i, day in enumerate(days)
            for symbol, sign in [("A", 1), ("B", -1)] for minute in (0, 5)
        ], columns=["symbol", "bar_start", "volume"])

    def test_slots_dst_and_input_order(self):
        bars = self.bars.iloc[::-1].copy()
        bars.index = [0] * len(bars)
        result = self.normalize(bars, 2)
        self.assertTrue(result.index.equals(bars.index))
        np.testing.assert_allclose(result.vol_log, np.log(bars.volume))
        np.testing.assert_allclose(result.vol_z.iloc[:4], np.array([-1, -1, 1, 1])*3/math.sqrt(2))
        self.assertTrue(result.vol_z.iloc[-8:].isna().all())

    def test_all_policies(self):
        bars = self.bars.iloc[::4].drop(columns="symbol")
        for center in (False, True):
            for policy in ("nan", "backfill", "expanding"):
                result = self.normalize(bars, 3, warmup=policy, center=center)
                expected = zscore(np.log(bars.volume), 3, warmup=policy, center=center)
                np.testing.assert_allclose(result.vol_z, expected)

    def test_invalid_volume_and_times(self):
        bars = self.bars.iloc[::4].copy()
        bars.iloc[1, 2] = 0
        result = self.normalize(bars, 2)
        self.assertTrue(np.isnan(result.vol_log.iloc[1]))
        self.assertEqual(result.vol_z.notna().tolist(), [False]*4 + [True]*2)
        for bad in (bars.assign(volume=-1), pd.concat([bars, bars]),
                    bars.assign(bar_start=bars.bar_start.dt.tz_localize(None))):
            with self.assertRaises(ValueError):
                self.normalize(bad, 2)


class RogersSatchellTests(unittest.TestCase):
    def test_round_trip_and_directional_bars(self):
        from tradeplans.analytics import rogers_satchell

        bars = pd.DataFrame(
            [[100, 110, 100, 100], [100, 110, 100, 110], [110, 110, 100, 100],
             [100, 100, 100, 100], [100, 110, 90, 100], [100, 110, 90, np.nan]],
            columns=["open", "high", "low", "close"], index=[1, 1, 2, 3, 4, 5],
        )
        expected = pd.Series([math.log(1.1)**2, 0, 0, 0,
                              math.log(1.1)**2 + math.log(.9)**2, np.nan],
                             index=bars.index, name="rs_var")
        pd.testing.assert_series_equal(rogers_satchell(bars), expected)
        pd.testing.assert_series_equal(rogers_satchell(bars * 10), expected)

    def test_invalid_candles(self):
        from tradeplans.analytics import rogers_satchell

        bar = pd.DataFrame([dict(open=10, high=12, low=8, close=11)])
        for bad in (bar.assign(high=10), bar.assign(low=0), bar.assign(close=np.inf),
                    bar.assign(open=7), bar.drop(columns="low")):
            with self.assertRaises(ValueError):
                rogers_satchell(bad)


class PeriodVolumeTests(unittest.TestCase):
    def test_daily_dates_and_instants(self):
        from tradeplans.analytics import normalize_volume

        days = pd.to_datetime(["2026-03-02", "2026-03-03", "2026-03-09",
                               "2026-03-10", "2026-03-16", "2026-03-17"])
        instants = (days + pd.Timedelta(hours=21)).tz_localize("America/New_York")
        for times in (days.date, instants.tz_convert("UTC")):
            bars = pd.DataFrame(dict(bar_start=times, volume=np.exp([1, 7, 2, 6, 3, 5])))
            z = normalize_volume(bars, 2, period="daily").vol_z
            self.assertTrue(z.iloc[:4].isna().all())
            np.testing.assert_allclose(z.iloc[4:], np.array([3, -3])/math.sqrt(2))

    def test_long_periods_use_every_observation_per_symbol(self):
        from tradeplans.analytics import normalize_volume

        dates = pd.to_datetime(["2026-01-02", "2026-01-08", "2026-01-16"])
        bars = pd.DataFrame(dict(symbol=["A", "B"]*3, bar_start=dates.repeat(2),
                                 volume=np.exp([1, 8, 2, 7, 3, 6]))).iloc[::-1]
        for period in ("weekly", "monthly", "quarterly", "yearly", "none"):
            out = normalize_volume(bars, 2, period=period)
            np.testing.assert_allclose(out.vol_z.iloc[:2], np.array([-3, 3])/math.sqrt(2))
            self.assertTrue(out.vol_z.iloc[2:].isna().all())
            self.assertTrue(out.index.equals(bars.index))
        with self.assertRaises(ValueError):
            normalize_volume(bars, 2, period="typo")


class CorrectedScoreTests(unittest.TestCase):
    def test_reference_slices(self):
        x = pd.Series([1., 4., 4., 7., 2., 8., 9.], index=[0, 0, 1, 2, 3, 4, 5])
        for width, center, policy, omit, correction in itertools.product(
                (2, 4, 5, 9), (True, False), ("nan", "expanding", "backfill"),
                (True, False), ("sample", "c4")):
            with self.subTest(options=(width, center, policy, omit, correction)):
                expected = []
                for i, value in enumerate(x):
                    left = i - (width // 2 if center else width)
                    if policy == "backfill":
                        left = max(0, min(left, len(x) - width))
                    indices = [j for j in range(len(x)) if left <= j < left + width]
                    full = len(indices) == width
                    sample = [x.iloc[j] for j in indices if not omit or j != i]
                    n = len(sample)
                    score = np.nan
                    if (full or policy == "expanding") and n >= 2 and max(sample) > min(sample):
                        score = (value - np.mean(sample)) / np.std(sample, ddof=1)
                        if correction == "c4":
                            score *= math.sqrt(2/(n-1))*math.gamma(n/2)/math.gamma((n-1)/2)
                    expected.append(score)
                actual = zscore(x, width, center=center, warmup=policy,
                                exclude_current=omit, correction=correction)
                np.testing.assert_allclose(actual, expected, atol=1e-12)

    def test_factor_causality_and_validation(self):
        x = pd.Series(range(15))
        corrected = zscore(x, 5, correction="c4", exclude_current=True)
        self.assertAlmostEqual(corrected.iloc[5]/zscore(x, 5).iloc[5], .9399856, places=6)
        pd.testing.assert_series_equal(corrected[:9], zscore(x[:9], 5, correction="c4"))
        with self.assertRaises(ValueError):
            zscore(x, 5, correction="unknown")
        with self.assertRaises(TypeError):
            zscore(x, 5, exclude_current=1)

    def test_omitted_extreme_missing_and_flat(self):
        for sample in ([1., 2., 1e12, 3., 4.], [1., 1., 9., 1., 1.],
                       [1., np.nan, 9., 3., 4.], [1., 2., np.nan, 3., 4.]):
            result = zscore(pd.Series(sample), 5, center=True, exclude_current=True)
            if sample[2] == 1e12:
                np.testing.assert_allclose(result.iloc[2], (1e12-2.5)/math.sqrt(5/3))
            else:
                self.assertTrue(result.isna().all())

    def test_grouped_volume(self):
        from tradeplans.analytics import normalize_volume

        days = pd.date_range("2026-01-05", periods=8, freq="7D")
        data = pd.DataFrame(dict(bar_start=days.repeat(2), symbol=["A", "B"]*8,
                                 volume=range(1, 17)))
        options = dict(center=True, exclude_current=True, warmup="expanding", correction="c4")
        result = normalize_volume(data, 5, period="daily", **options)
        for symbol in ("A", "B"):
            subset = data.symbol == symbol
            expected = zscore(np.log(data.volume[subset]), 5, **options)
            np.testing.assert_allclose(result.vol_z[subset], expected)
