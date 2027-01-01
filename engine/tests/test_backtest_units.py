"""回測不能因日後除權息或分割而改寫先前報價、張數與盈虧。"""

from dataclasses import replace

import pandas as pd
import pytest

from engine.adjust import adjust_prices, forward_prices, prices_as_of
from engine.backtest.plan import Planner
from engine.backtest.sim import simulate
from engine.scoring.indicators import StockFrames
from engine.signals.levels import compute_levels
from engine.tests.test_weekly import DATES, S, plans, prices

NO_SLIP = replace(S, backtest={**S.backtest, "slippage": 0})
OHLC = ["open", "high", "low", "close"]


def test_continuous_prices_match_daily_adjusted_history_without_rewriting_past():
    p = prices().astype(float)
    p.loc[DATES[1]:, OHLC] *= .97
    p.loc[DATES[3]:, OHLC] *= .25
    events = [(DATES[3].date(), .25), (DATES[1].date(), .97)]
    adjusted = forward_prices(p, events)
    assert adjusted["quote_scale"].tolist() == [1, .97, .97, .2425]
    assert adjusted["close"].tolist() == [100] * 4
    assert adjusted["volume"].equals(p["volume"])
    assert "quote_scale" not in p
    for day in DATES:
        expected = adjust_prices(p.loc[:day], [(d, f) for d, f in events if d <= day.date()])
        daily = prices_as_of(adjusted, day.date())
        pd.testing.assert_frame_equal(daily[OHLC], expected[OHLC], check_exact=False)
        pd.testing.assert_frame_equal(forward_prices(p.loc[:day], events), adjusted.loc[:day])
        assert compute_levels(daily, None, day.date(), S.risk) == compute_levels(expected, None, day.date(), S.risk)
    with pytest.raises(ValueError, match="係數"):
        forward_prices(p, [(DATES[1].date(), 0)])


def after_split():
    frame = prices().astype(float)
    frame.loc[pd.Timestamp("2025-04-03")] = [400, 400, 404, 396, 10000]
    return forward_prices(frame.sort_index(), [(DATES[0].date(), 0.25)])


def test_quote_used_for_cap_and_board_lot_after_prior_split():
    p = after_split()
    f = StockFrames("A", p, pd.DataFrame(), pd.DataFrame(), pd.DataFrame())
    planner = Planner(NO_SLIP, {"A": f}, {}, {}, {"A": 1234})
    assert planner._frames_on(DATES[0].date())["A"].market_cap == 123400
    r = simulate(plans(["A"]), {"A": p}, DATES, NO_SLIP, {})
    assert not r["anomalies"] and not r["trades"]
    h = r["open_positions"][0]
    assert (h["entry"], h["last"], h["shares"]) == (100, 100, 1000)
    assert r["final_value"] == 1_000_000 - 142


def test_adjusted_pending_orders_count_nominal_exposure():
    ids = list("ABCD")
    cfg = replace(NO_SLIP, backtest={**NO_SLIP.backtest, "allow_odd_lots": False})
    r = simulate(plans(ids), {sid: after_split() for sid in ids}, DATES, cfg, {sid: ["群"] for sid in ids})
    assert len(r["open_positions"]) == 3
    assert sum(x["shares"] * x["entry"] for x in r["open_positions"]) == 300_000


def test_order_expires_if_quoted_units_change_before_fill():
    p = prices().astype(float)
    p.loc[DATES[1]:, OHLC] *= .5
    f = forward_prices(p, [(DATES[1].date(), .5)])
    r = simulate(plans(["A"]), {"A": f}, DATES, NO_SLIP, {})
    assert not r["open_positions"] and not r["trades"]
    assert r["final_value"] == 1_000_000 and r["skipped"]["限價未成交"] == 1


def test_split_after_buy_does_not_trigger_a_false_stop_or_rewrite_prefix():
    raw = prices().astype(float)
    raw.loc[DATES[2]:, OHLC] *= .5
    raw.loc[DATES[3], OHLC] = [52, 53, 51, 52]
    f = forward_prices(raw, [(DATES[2].date(), .5)])
    book = plans(["A"])
    book[DATES[2].date()].scores["A"] = {"short": {"total": 10, "date": DATES[2].date().isoformat()}}
    early = simulate(book, {"A": raw.iloc[:2]}, DATES[:2], NO_SLIP, {})
    r = simulate(book, {"A": f}, DATES, NO_SLIP, {})
    assert not r["anomalies"] and not r["open_positions"]
    assert r["equity"][:2] == early["equity"]
    assert r["equity"][2][1] == r["equity"][1][1]
    t, = r["trades"]
    assert (t["shares"], t["entry"], t["exit"], t["reason"]) == (1000, 100, 52, "score_drop")
    assert t["pnl"] == 4000 - 142 - 148 - 312
    assert r["final_value"] == 1_000_000 + t["pnl"]


def test_stop_on_ex_day_uses_same_economic_value():
    raw = prices().astype(float)
    raw.loc[DATES[2]:, OHLC] = [44, 45, 43, 44]
    f = forward_prices(raw, [(DATES[2].date(), .5)])
    r = simulate(plans(["A"]), {"A": f}, DATES, NO_SLIP, {})
    t, = r["trades"]
    assert (t["reason"], t["exit"], t["shares"]) == ("stop_loss", 44, 1000)
    assert t["pnl"] == -12000 - 142 - 125 - 264
    assert not r["anomalies"]
