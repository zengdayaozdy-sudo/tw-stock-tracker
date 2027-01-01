"""事件研究的時區、預告假設與重算。"""

from datetime import date, datetime, time

import pandas as pd
import pytest

from engine.backtest.international import counts, event_plans, impacts_by_day, visible_releases
from engine.backtest.plan import Planner
from engine.config import TZ
from engine.tests.test_backtest import SETTINGS, _universe

REPORT = {"symbol": "TSM", "published_at": "2026-07-16T20:00:00+00:00", "epsActual": 0.8, "epsEstimate": 1}
CUTOFF = datetime(2026, 7, 16, 23, tzinfo=TZ)


def test_release_visibility():
    assert visible_releases([REPORT], CUTOFF) == []
    pending = visible_releases([REPORT], CUTOFF, True)
    assert pending == [{"symbol": "TSM", "date": "2026-07-16", "hour": None}]
    scheduled = dict(REPORT, scheduled_at="2026-07-15T12:00:00Z")
    assert visible_releases([scheduled], CUTOFF) == pending
    assert visible_releases([scheduled], CUTOFF.replace(day=14), True) == []
    assert visible_releases([REPORT], CUTOFF.replace(day=17))[0]["epsActual"] == 0.8
    with pytest.raises(ValueError, match="時區"):
        visible_releases([dict(REPORT, published_at="2026-07-16")], CUTOFF)


def test_window_and_dedup():
    stamp = int(CUTOFF.timestamp())
    data = {"news": [{"headline": "TSMC raises guidance", "datetime": stamp + 1},
                     {"headline": "TSMC cuts forecast", "datetime": stamp - 72 * 3600 - 1}],
            "earnings": [REPORT]}
    cal = pd.date_range("2026-07-16", periods=5)
    results = impacts_by_day(SETTINGS.scoring["finnhub"], cal, {"2330", "3131"}, data, time(23))
    assert CUTOFF.date() not in results
    assert counts(results) == {"news": 1, "earnings": 1}
    assert len(results[date(2026, 7, 17)]["2330"]) == 2
    assert date(2026, 7, 20) not in results


def test_rebuild_candidates_without_mutating_base():
    stocks, groups, series = _universe()
    planner = Planner(SETTINGS, stocks, groups, series, {})
    for ts in stocks["1111"].prices.index[-60:]:
        d = ts.date()
        base = planner.day(d)
        if base.candidates:
            break
    assert base.candidates
    sid = base.candidates[0].stock_id
    horizon = base.candidates[0].horizons[0]
    total = base.scores[sid][horizon]["total"]
    impacts = {d: {sid: [{"type": "pending", "sign": -1, "direct": True, "reason": "預計公布財報"}]}}
    assert event_plans(planner, {d: base}, impacts, ["news"])[d] is base
    rebuilt = event_plans(planner, {d: base}, impacts, ["pending"])[d]
    assert sid not in [c.stock_id for c in rebuilt.candidates]
    assert rebuilt.scores[sid][horizon]["finnhub"]["exit_total"] == total
    assert planner.day(d) == base
