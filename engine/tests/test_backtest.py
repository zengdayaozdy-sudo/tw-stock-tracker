"""回測單元測試：手續費、績效指標、參數覆寫、不偷看未來、模擬可重現。"""

import dataclasses
from datetime import date

import numpy as np
import pandas as pd
import pytest

from engine.backtest.plan import CachedIndicators, Planner
from engine.backtest.report import build_metrics, cagr, max_drawdown, render_markdown, trade_metrics
from engine.backtest.runner import apply_overrides, parse_sets, periods
from engine.backtest.sim import TwStockCommission, simulate
from engine.config import ConfigError, load_settings
from engine.scoring.indicators import StockFrames, compute_all
from engine.tests.test_scoring import AS_OF, frames

SETTINGS = load_settings("free")


def test_commission():
    c = TwStockCommission()
    assert c._getcommission(1000, 100, False) == 142                 # 買進：0.1425% 捨去
    assert c._getcommission(-1000, 100, False) == 142 + 300          # 賣出：加 0.3% 證交稅
    assert c._getcommission(10, 10, False) == 20                     # 最低 20 元


def test_metrics():
    pts = [(date(2024, 1, 1), 100.0), (date(2024, 7, 1), 130.0), (date(2025, 1, 1), 110.0)]
    assert max_drawdown(pts) == pytest.approx(110 / 130 - 1)
    assert cagr(pts) == pytest.approx(0.0997, abs=1e-3)
    m = trade_metrics([{"pnl": 100, "pnl_pct": 0.1, "days": 10, "reason": "trailing_stop"},
                       {"pnl": -50, "pnl_pct": -0.05, "days": 4, "reason": "stop_loss"}])
    assert m["win_rate"] == 0.5 and m["expectancy_pct"] == pytest.approx(0.025)
    assert m["exit_reasons"] == {"trailing_stop": 1, "stop_loss": 1}
    assert trade_metrics([])["win_rate"] is None


def test_overrides():
    s = apply_overrides(SETTINGS, parse_sets(["risk.stop_loss.percent=0.06", "backtest.allow_odd_lots=false"]))
    assert s.risk["stop_loss"]["percent"] == 0.06 and s.backtest["allow_odd_lots"] is False
    assert SETTINGS.risk["stop_loss"]["percent"] == 0.10            # 原設定不受影響
    with pytest.raises(ConfigError):
        apply_overrides(SETTINGS, {"risk.nope": "1"})
    with pytest.raises(ConfigError):
        apply_overrides(SETTINGS, {"plans.free": "1"})
    with pytest.raises(ConfigError):                                 # 權重加總必須為 1
        apply_overrides(SETTINGS, {"scoring.weights.short.technical": "0.9"})


def test_periods_split():
    p = periods(SETTINGS, date(2026, 11, 6))
    assert p["tune"][0] == date(2023, 1, 2) and p["holdout"][1] == date(2026, 11, 6)
    assert p["tune"][1] == date(2025, 11, 6) and p["holdout"][0] == date(2025, 11, 7)


def test_cached_indicators_match_full_compute():
    f = frames("1111", 0.002, foreign=100_000, growth=0.02)
    cache = CachedIndicators({"1111": f}, SETTINGS.scoring)
    d = date(2026, 3, 13)
    a, b = cache(f, d, SETTINGS.scoring), compute_all(f, d, SETTINGS.scoring)
    for k in a:
        assert a[k].current(d) == pytest.approx(b[k].current(d), nan_ok=True), k


def _universe(n_days=900):
    stocks = {"1111": frames("1111", 0.002, 200_000, 0.02, seed=1, n=n_days),
              "2222": frames("2222", -0.001, -50_000, 0.0, seed=2, n=n_days),
              "3333": frames("3333", 0.001, 50_000, 0.01, seed=3, n=n_days)}
    groups = {"測試族群": ("custom", set(stocks))}
    idx = stocks["1111"].prices.index
    taiex = [(d.date(), 20000 * (1.0003 ** i)) for i, d in enumerate(idx)]
    return stocks, groups, {"taiex": taiex}


def test_plan_does_not_look_ahead():
    stocks, groups, series = _universe()
    d = date(2026, 6, 5)
    base = Planner(SETTINGS, stocks, groups, series, {}).day(d)

    # 把 d 之後的資料全部改成極端值，d 當天的計畫必須完全相同
    future = {}
    for sid, f in stocks.items():
        p = f.prices.copy()
        p.loc[p.index > pd.Timestamp(d), ["open", "high", "low", "close"]] *= 3
        c = f.chips.copy()
        c.loc[c.index > pd.Timestamp(d), "foreign_net"] = -1e9
        fin = f.financials.copy()
        fin.loc[pd.to_datetime(fin["published_date"]) > pd.Timestamp(d), "metrics"] = [{"revenue": 1.0}] * int(
            (pd.to_datetime(fin["published_date"]) > pd.Timestamp(d)).sum())
        future[sid] = StockFrames(sid, p, c, f.valuations, fin, f.industry)
    taiex = [(t, v * (5 if t > d else 1)) for t, v in series["taiex"]]
    other = Planner(SETTINGS, future, groups, {"taiex": taiex}, {}).day(d)

    assert other.light == base.light
    assert other.scores == base.scores
    assert [(c.stock_id, c.levels.entry_high) for c in other.candidates] == \
        [(c.stock_id, c.levels.entry_high) for c in base.candidates]


def test_simulation_deterministic_and_charges_costs():
    stocks, groups, series = _universe(700)
    settings = dataclasses.replace(SETTINGS, backtest={**SETTINGS.backtest, "initial_capital": 2_000_000})
    planner = Planner(settings, stocks, groups, series, {})
    calendar = stocks["1111"].prices.index[-260:]
    plans = {t.date(): planner.day(t.date()) for t in calendar}
    prices = {sid: f.prices for sid, f in stocks.items()}
    groups_of = {sid: ["測試族群"] for sid in stocks}
    r1 = simulate(plans, prices, calendar, settings, groups_of)
    r2 = simulate(plans, prices, calendar, settings, groups_of)
    assert r1["trades"] == r2["trades"] and r1["final_value"] == r2["final_value"]   # 可重現
    assert sum(1 for p in plans.values() if p.candidates) > 0
    assert r1["trades"] or r1["open_positions"]                                       # 有實際下單
    for t in r1["trades"]:
        gross = (t["exit"] - t["entry"]) * t["shares"]
        assert t["pnl"] < gross                                                       # 已扣手續費與證交稅
        assert t["closed"] > t["opened"]                                              # 隔日以後才出場
    m = build_metrics(r1, {"taiex": series["taiex"]}, calendar[0].date(), calendar[-1].date())
    assert m["benchmarks"]["taiex"]["total_return"] > 0
    text = render_markdown(m, "tune", "免費模式", ["選擇偏差"], {"overrides": {}})
    assert "回測報告｜調參區間" in text and "選擇偏差" in text and "年化報酬" in text
    assert not np.isnan(m["final_value"])
    assert AS_OF  # 與評分測試共用同一組日期


def test_bearish_stop_changes_never_create_short_positions():
    """大盤燈號每天在偏空與中性之間切換，停損單每天改價：不可出現兩張停損單都成交而變成空單。"""
    stocks, groups, series = _universe(700)
    settings = dataclasses.replace(SETTINGS, backtest={**SETTINGS.backtest, "initial_capital": 2_000_000})
    planner = Planner(settings, stocks, groups, series, {})
    calendar = stocks["1111"].prices.index[-260:]
    plans = {t.date(): planner.day(t.date()) for t in calendar}
    for i, p in enumerate(plans.values()):
        p.light = "bearish" if i % 2 else "neutral"
    prices = {sid: f.prices for sid, f in stocks.items()}
    r = simulate(plans, prices, calendar, settings, {sid: ["測試族群"] for sid in stocks})
    assert r["anomalies"] == []
    assert all(0 <= e <= 1.0001 for _d, e in r["exposure"])
    for t in r["trades"]:
        assert t["shares"] > 0


# ---------- 還原股價與資料清理 ----------

def test_adjust_prices_back_adjusts_only_history():
    from engine.adjust import adjust_points, adjust_prices

    idx = pd.to_datetime(["2025-06-16", "2025-06-17", "2025-06-18", "2025-06-19"])
    p = pd.DataFrame({"open": [188.0, 188.0, 47.2, 47.0], "high": [190.0, 190.0, 48.0, 47.5],
                      "low": [187.0, 187.0, 47.0, 46.5], "close": [188.65, 188.65, 47.57, 47.1],
                      "volume": [1.0, 1.0, 4.0, 4.0]}, index=idx)
    out = adjust_prices(p, [(date(2025, 6, 18), 47.16 / 188.65)])         # 0050 一拆四
    assert out["close"].iloc[1] == pytest.approx(47.16)                   # 分割前一天換算成分割後價格
    assert out["close"].iloc[-1] == 47.1                                  # 最新價格不變
    assert out["volume"].tolist() == [1.0, 1.0, 4.0, 4.0]                 # 成交量不調整
    pts = adjust_points([(date(2025, 6, 17), 188.65), (date(2025, 6, 19), 47.1)], [(date(2025, 6, 18), 0.25)])
    assert pts[-1][1] / pts[0][1] - 1 == pytest.approx(47.1 / (188.65 * 0.25) - 1)
    assert adjust_prices(p, None) is p


def test_zero_price_rows_skipped_and_adjustments_parsed():
    from engine.sources.archive import parse_actions, parse_daily

    day = date(2025, 7, 31)
    daily = {"stat": "OK", "date": "20250731", "tables": [{"title": "每日收盤行情",
             "fields": ["證券代號", "收盤價"], "data": [["2317", "161"], ["2330", "0"]]}]}
    assert [r["stock_id"] for r in parse_daily(daily, "twse", "prices", day)] == ["2317"]
    adj = parse_actions({"stat": "OK", "fields": ["資料日期", "股票代號", "除權息前收盤價", "除權息參考價"],
                         "data": [["115年06月11日", "2330", 2255.0, 2248.99], ["115年06月12日", "2330", 10, 10]]},
                        "dividend", day, date(2026, 6, 12), {"2330"})
    assert adj == [{"stock_id": "2330", "date": date(2026, 6, 11), "kind": "dividend",
                    "before_price": 2255.0, "after_price": 2248.99}]


def test_exposure_metrics():
    from datetime import date as _d

    from engine.backtest.report import exposure_metrics

    m = exposure_metrics([(_d(2026, 1, 1), 0.0), (_d(2026, 1, 2), 0.5), (_d(2026, 1, 3), 1.0), (_d(2026, 1, 4), 0.5)])
    assert m["avg_exposure"] == 0.5 and m["invested_days"] == 0.75
    assert exposure_metrics([]) == {"avg_exposure": None, "invested_days": None}


def test_cached_release_cutoff_reverse_dates_and_daily_valuation(monkeypatch):
    from engine.backtest import plan
    from engine.scoring.indicators import fundamental

    stock = frames("1111", 0.001, growth=0.02)
    cfg = SETTINGS.scoring
    stock.valuations["pe"] = np.nan
    stock.valuations.loc[pd.Timestamp("2026-03-05"), "pe"] = 23.4
    cached = CachedIndicators({"1111": stock}, cfg)
    calls = []

    def compute(fin, val, day, rules):
        calls.append(day)
        return fundamental(fin, val, day, rules)

    monkeypatch.setattr(plan, "fundamental", compute)
    for day in (4, 5, 9, 10, 11, 4):
        as_of = date(2026, 3, day)
        got = cached(stock, as_of, cfg)
        for key, base in fundamental(stock.financials, stock.valuations, as_of, cfg).items():
            assert base.extras == got[key].extras
            pd.testing.assert_series_equal(got[key].history(as_of), base.history(as_of))
    assert [d.day for d in calls] == [4, 10, 4]


def test_signal_history_no_future_nonfinite_or_left_boundary():
    from engine.scoring.indicators import DAILY, Indicator

    dates = pd.to_datetime(["2024-02-29", "2023-02-28", "2024-02-28", "2024-03-01", "2023-03-01"])
    ind = Indicator(pd.Series([np.inf, 8.0, 12.0, 100.0, np.nan], index=dates), DAILY)
    day = date(2024, 2, 29)
    assert ind.history(day, after=pd.Timestamp("2023-02-28")).tolist() == [12.0]
    assert ind.history_values(day, after=pd.Timestamp("2023-02-28")).tolist() == [12.0]
    assert ind.current(day, 1) == 12 and ind.current(day, 0) is None
    assert ind.current(date(2022, 1, 1)) is None


def test_cash_only_replay_uses_calendar_and_skips_unrelated_prices(monkeypatch):
    from engine.backtest import sim
    from engine.backtest.plan import DayPlan

    prices = {sid: f.prices for sid, f in _universe()[0].items()}
    dates = prices["1111"].index[-10:]
    built = []
    build = sim.build_feed

    def count(df, calendar):
        built.append(id(df))
        return build(df, calendar)

    monkeypatch.setattr(sim, "build_feed", count)
    plans = {d.date(): DayPlan(d.date(), "neutral") for d in dates}
    result = simulate(plans, prices, dates, SETTINGS, {})
    assert len(built) == 1
    assert result["trades"] == []
    assert result["equity"] == [(d.date(), SETTINGS.backtest["initial_capital"]) for d in dates]
    assert result["exposure"] == [(d.date(), 0) for d in dates]
