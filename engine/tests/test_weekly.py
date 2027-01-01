from datetime import date

import pandas as pd
import pytest

from engine.backtest.plan import Candidate, DayPlan
from engine.backtest.runner import BacktestError
from engine.backtest.sim import simulate
from engine.backtest.weekly import MIN_SCORE, choose, prefix, screen, stress_results, variants, windows
from engine.config import load_settings
from engine.signals.levels import Levels

S = load_settings("free")
DATES = pd.bdate_range("2025-04-07", periods=4)
OBJ = {"min_trades": 30, "max_drawdown": -0.15}


def plans(ids):
    result = {d: DayPlan(d, "neutral") for d in DATES.date}
    day = result[DATES[0].date()]
    for sid in ids:
        day.candidates.append(Candidate(sid, ["short", "long"], 67, {}, Levels(100, 98, 100, 90, 150)))
        day.scores[sid] = {"short": {"total": 67}, "long": {"total": 62}}
    return result


def prices():
    return pd.DataFrame({"open": 100, "close": 100, "high": 101, "low": 99, "volume": 10000}, index=DATES)


@pytest.mark.parametrize("suspended", ["missing", "zero"])
def test_suspended_buy_expires(suspended):
    p = prices()
    if suspended == "missing":
        p = p.drop(DATES[1])
    else:
        p.loc[DATES[1], "volume"] = 0
    r = simulate(plans(["A"]), {"A": p}, DATES, S, {})
    assert not r["trades"] and not r["open_positions"]
    assert r["skipped"]["限價未成交"] == 1


def test_suspended_sell_waits_until_resumed():
    p = prices().drop(DATES[2])
    ps = plans(["A"])
    ps[DATES[1].date()].scores["A"] = {"short": {"total": 10, "date": DATES[1].date().isoformat()}}
    r = simulate(ps, {"A": p}, DATES, S, {})
    assert r["trades"][0]["closed"] == DATES[3].date().isoformat()
    assert r["trades"][0]["reason"] == "score_drop"


def test_pending_orders_reserve_group_exposure():
    ids = ["A", "B", "C", "D"]
    r = simulate(plans(ids), {sid: prices() for sid in ids}, DATES, S, {sid: ["同族群"] for sid in ids})
    value = sum(x["shares"] * x["entry"] for x in r["open_positions"])
    assert 0 < value <= S.backtest["initial_capital"] * S.risk["position"]["max_group_pct"]


def test_cached_plans_are_not_mutated():
    p = plans(["A"])
    day = DATES[0].date()
    assert screen(p, 65)[day].candidates[0].horizons == ["short"]
    assert not screen(p, 70)[day].candidates
    assert p[day].candidates[0].horizons == ["short", "long"]
    assert list(variants(S, {MIN_SCORE: [60, 65, 65]})) == [{}, {MIN_SCORE: 65}]
    for bad in [{MIN_SCORE: [55]}, {"risk.stop_loss.percent": [0.08]}]:
        with pytest.raises(BacktestError):
            list(variants(S, bad))


def test_cutoff_excludes_first_validation_day_and_its_trades():
    w1, w2 = windows(pd.bdate_range("2025-01-01", periods=101), 2)
    assert w1[-1] < w2[0] and len(w1) + len(w2) == 51
    r = {"equity": [(date(2025, 1, 1), 100), (date(2025, 1, 2), 101), (w1[0].date(), 2)],
         "trades": [{"closed": "2025-01-02"}, {"closed": w1[0].date().isoformat()}]}
    m = prefix(r, w1[0].date())
    assert m["trades"] == 1 and m["max_drawdown"] == 0


def test_select_uses_prefix_only_and_rejects_unsafe_trials():
    safe = {"trades": 30, "max_drawdown": -0.12, "cagr": 0.20}
    unsafe = {**safe, "max_drawdown": -0.18, "cagr": 0.40}
    rows = [{"changes": {}, "metrics": unsafe, "prefix": [safe]},
            {"changes": {}, "metrics": safe, "prefix": [unsafe], "stress": unsafe}]
    assert choose(rows, OBJ, 0) == 0 and choose(rows, OBJ) == 1
    assert choose(rows[:1], OBJ) is None
    assert stress_results(rows, OBJ) == {"passed": 0, "best_stress": None}


def test_size_controls_include_failed_baseline_and_stress(monkeypatch):
    from types import SimpleNamespace

    from engine.backtest import weekly

    cfg = weekly.load_tune_config()
    ctx = SimpleNamespace(calendar=pd.bdate_range("2023-01-03", periods=100), frames={"A": 1}, warnings=[])
    moves = [{}, {weekly.POSITION_LIMIT: 0.06}, {MIN_SCORE: 70}]
    metric = {"start": "2023-01-03", "end": "2023-05-22", "cagr": 0.05, "max_drawdown": -0.20,
              "total_return": 0.01, "win_rate": 0.4, "trades": 31, "benchmarks": {}}
    trials = [{"changes": c, "metrics": metric, "prefix": [metric, metric]} for c in moves]
    monkeypatch.setattr(weekly, "replay", lambda *a, **kw: (metric, {}))
    summary = weekly.evaluate_search(ctx, {}, S, cfg, trials)
    assert summary["best_stress"] is None and "stress" not in trials[2]
    assert trials[1]["stress"] == metric
    assert "| 6% | +5.00% | -20.00% | +5.00% | -20.00% | 31 |" in weekly.render(summary)
