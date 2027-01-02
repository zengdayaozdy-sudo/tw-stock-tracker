"""比較不同時間精度、同日多筆、缺值與過期日，不讓時間索引加速改變可見資料。"""

from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest

from engine.scoring.indicators import DAILY, Indicator
from engine.signals.entry import institutional_streak


@pytest.mark.parametrize("unit", ["s", "ms", "us", "ns"])
def test_indicator_windows_match_pandas(unit):
    times = pd.DatetimeIndex([pd.Timestamp(v) for v in (
        "2026-06-30 13:30", "2026-06-30 13:30", "2026-07-02", "2026-06-28", "2026-07-05",
        "2026-07-06 17:59:59", "2026-07-07", "2026-07-08 08:00", "2026-07-14")]).as_unit(unit)
    series = pd.Series([1, 2, np.nan, 0, np.inf, 3, -np.inf, 4, 5], index=times)
    expected = series[np.isfinite(series)].sort_index(kind="stable")
    indicator = Indicator(series, DAILY)
    start = date(2026, 6, 27)
    for i in range(25):
        day = start + timedelta(days=i)
        for cutoff in (day, pd.Timestamp(day) + pd.Timedelta(hours=13, minutes=30)):
            observed = expected[expected.index <= pd.Timestamp(cutoff)]
            for stale in (None, 0, 1, 7):
                value = None
                if not observed.empty and (stale is None or (pd.Timestamp(cutoff)-observed.index[-1]).days <= stale):
                    value = float(observed.iat[-1])
                assert indicator.current(cutoff, stale) == value
            for after in (None, pd.Timestamp(cutoff) - pd.Timedelta(days=5), pd.Timestamp("2026-06-30 13:30")):
                target = observed if after is None else observed[observed.index > after]
                pd.testing.assert_series_equal(indicator.history(cutoff, after=after), target)
                np.testing.assert_array_equal(indicator.history_values(cutoff, after=after), target.to_numpy())


def test_nat_timezone_and_empty_series():
    day = pd.Timestamp("2026-01-07", tz="Asia/Taipei")
    for index in (pd.DatetimeIndex([day, pd.NaT]), pd.DatetimeIndex([day, day + pd.Timedelta(hours=1)])):
        ind = Indicator(pd.Series([11, 13], index=index), DAILY)
        assert ind.current(day, 0) == 11
        assert ind.history_values(day).tolist() == [11]
    blank = Indicator(pd.Series(dtype=float, index=pd.DatetimeIndex([])), DAILY)
    assert blank.current(day.date()) is None
    assert not len(blank.history_values(day.date()))


@pytest.mark.parametrize("dtype", ["float64", "Float64", "Int64"])
def test_streak_does_not_mutate_missing_buys_or_read_past_cutoff(dtype):
    days = pd.date_range("2026-12-28", periods=4)
    data = pd.DataFrame({"foreign_net": [2, 3, None, -100], "trust_net": [-3, None, 7, -50]}, index=days, dtype=dtype)
    original = data.copy()
    assert institutional_streak(data, days[2].date(), 2) == {"days": 2, "net_shares": 10}
    assert not institutional_streak(data, days[2].date(), 3)
    assert not institutional_streak(data, days[1].date(), 3)
    assert not institutional_streak(data, days[3].date(), 2)
    pd.testing.assert_frame_equal(data, original)
