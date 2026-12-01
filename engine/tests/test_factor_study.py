"""因子有效性研究：能在假資料上跑完，且分數只用當天以前的資料。"""

from datetime import date

import pandas as pd

from engine.backtest.factor_study import render, run_study, summarize
from engine.backtest.runner import Context
from engine.tests.test_backtest import SETTINGS
from engine.tests.test_scoring import frames


def _ctx(n_stocks=12, n_days=700):
    stocks = {f"{1000 + i}": frames(f"{1000 + i}", 0.0015 - i * 0.0003, 50_000 * (6 - i), 0.01, seed=i, n=n_days)
              for i in range(n_stocks)}
    groups = {"測試族群": ("custom", set(stocks))}
    idx = next(iter(stocks.values())).prices.index
    cal = idx[-120:]
    return Context(cal[0].date(), cal[-1].date(), stocks, groups, {}, {}, {}, cal, None, [])


def test_factor_study_runs_and_has_no_lookahead():
    ctx = _ctx()
    res = run_study(ctx, SETTINGS, step=10)
    assert res["rows"] and res["panel"]
    first = res["panel"][0]
    assert "total:short" in first and "fwd_5" in first and "raw:reversal_5d" in first

    # 把未來價格改成極端值：分數不可改變，只有之後報酬會變
    d0 = pd.Timestamp(first["date"])
    for f in ctx.frames.values():
        f.prices.loc[f.prices.index > d0 + pd.Timedelta(days=30), ["open", "high", "low", "close"]] *= 2
    res2 = run_study(ctx, SETTINGS, step=10)
    a = {r["stock_id"]: r["total:short"] for r in res["panel"] if r["date"] == first["date"]}
    b = {r["stock_id"]: r["total:short"] for r in res2["panel"] if r["date"] == first["date"]}
    assert a == b

    df = summarize(res["rows"], date(2000, 1, 1), date(2100, 1, 1), 10)
    assert {"factor", "h", "ic", "t", "spread"} <= set(df.columns)
    text = render(res, {"全期": (date(2000, 1, 1), date(2100, 1, 1))})
    assert "短線總分" in text
