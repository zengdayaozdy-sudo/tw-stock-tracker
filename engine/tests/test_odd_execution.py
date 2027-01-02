"""盤中零股僅變更成交撮合。一般行情、交易日曆與收盤評分保持原樣。"""

from dataclasses import replace

import pytest

from engine.adjust import forward_prices
from engine.backtest.odd_lots import OddQuote
from engine.backtest.sim import simulate
from engine.tests.test_weekly import DATES, S, plans, prices

SMALL = replace(S, backtest={**S.backtest, "initial_capital": 500_000, "slippage": 0})
ENTRY = OddQuote(99, 100, 98, 99, 700)
ZERO = OddQuote(None, None, None, None, 0)


def quote_days(*values):
    return {("A", day): quote for day, quote in zip(DATES.date[1:], values, strict=False) if quote is not None}


def run(quotes, *, frame=None, cfg=SMALL, drop=False):
    signals = plans(["A"])
    if drop:
        day = DATES[1].date()
        signals[day].scores["A"] = {"short": {"total": 10, "date": day.isoformat()}}
    return simulate(signals, {"A": prices() if frame is None else frame}, DATES, cfg, {}, odd_quotes=quotes)


def test_separate_execution_preserves_ordinary_mark_and_normal_lots():
    initial = prices()
    result = run(quote_days(ENTRY, ENTRY, ENTRY), frame=initial)
    pos = result["open_positions"][0]
    assert (pos["shares"], pos["entry"], pos["last"]) == (600, 99, 100)
    assert result["odd_lots"]["bought"] == 1
    assert initial.equals(prices())
    assert run(None)["open_positions"][0]["entry"] == 100
    round_lot = run({}, cfg=S)
    assert round_lot.pop("odd_lots") == {}
    assert round_lot == run(None, cfg=S)


@pytest.mark.parametrize("quote,reason", [(None, "missing"), (ZERO, "no_volume"),
                                           (ENTRY._replace(volume=599), "insufficient_volume")])
def test_missing_or_insufficient_odd_volume_cannot_use_round_lot_prices(quote, reason):
    r = run(quote_days(quote, ENTRY, ENTRY))
    assert not r["trades"] and not r["open_positions"]
    assert r["odd_lots"][reason] == 1
    assert r["skipped"]["限價未成交"] == 1


def test_odd_high_low_determine_limit_and_stop():
    no_trade = run(quote_days(OddQuote(104, 105, 102, 104, 2000)))
    assert not no_trade["open_positions"]
    stop = run(quote_days(OddQuote(103, 105, 99, 102, 2000), OddQuote(85, 86, 83, 84, 600)))
    trade = stop["trades"][0]
    assert (trade["entry"], trade["exit"], trade["reason"]) == (100, 85, "stop_loss")
    assert stop["odd_lots"]["sold"] == 1
    assert not stop["anomalies"]


def test_odd_sell_waits_for_available_volume():
    r = run(quote_days(ENTRY, ZERO, OddQuote(103, 104, 99, 101, 600)), drop=True)
    t = r["trades"][0]
    assert t["closed"] == DATES[3].date().isoformat()
    assert (t["exit"], t["reason"]) == (103, "score_drop")
    assert r["odd_lots"]["no_volume"] == 1


@pytest.mark.parametrize("kind", ["suspended", "split_between", "missing_date"])
def test_no_odd_execution_on_suspended_day_or_after_unit_change(kind):
    p = prices().astype(float)
    if kind == "suspended":
        p.loc[DATES[1], "volume"] = 0
    elif kind == "missing_date":
        p = p.drop(DATES[1])
    else:
        p = forward_prices(p, [(DATES[1].date(), .5)])
    r = run(quote_days(ENTRY, ENTRY, ENTRY), frame=p)
    assert not r["trades"] and not r["open_positions"]


def test_odd_quote_scale_converts_actual_volume_and_execution_price():
    p = prices().astype(float)
    p["quote_scale"] = .5
    p[["open", "high", "low", "close"]] *= 2
    assert not run(quote_days(ENTRY._replace(volume=599)), frame=p)["open_positions"]
    result = run(quote_days(ENTRY, ENTRY, ENTRY), frame=p)
    pos = result["open_positions"][0]
    assert (pos["shares"], pos["entry"], pos["last"]) == (600, 99, 100)


def test_odd_lot_missing_order_quotes_suppress_metrics_but_report_proven_zero(monkeypatch):
    from engine.backtest import weekly

    def replay(ctx, plans, settings, changes, stress, odd_quotes):
        return {"cagr": .1, "max_drawdown": -.12, "trades": 10}, {"odd_lots": odd_quotes}

    monkeypatch.setattr(weekly, "replay", replay)
    missing = weekly._odd_run(None, {}, S, {}, .001, {"missing": 1})
    assert missing["missing"] == 1 and missing["metrics"] is None
    known = weekly._odd_run(None, {}, S, {}, .001, {"no_volume": 3, "sold": 8})
    assert known["no_volume"] == 3 and known["sold"] == 8 and known["metrics"]["trades"] == 10
