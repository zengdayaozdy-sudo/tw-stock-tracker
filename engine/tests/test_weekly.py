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


def test_quarterly_windows_exclude_unfinished_year_and_missing_months():
    from engine.backtest.weekly import quarterly_windows

    cal = pd.bdate_range("2023-01-03", "2026-02-18")
    blocks = list(quarterly_windows(cal, date(2026, 2, 18)))
    assert len(blocks) == 9
    assert blocks[0][0] == cal[0] and blocks[-1][-1] == pd.Timestamp("2025-12-31")
    assert all(len(w.to_period("M").unique()) == 12 for w in blocks)
    incomplete = cal[cal.to_period("M") != pd.Period("2023-06")]
    assert len(list(quarterly_windows(incomplete, date(2026, 2, 18)))) == 7
    assert not list(quarterly_windows(cal[:65], date(2023, 4, 30)))


def test_stability_freezes_candidates_and_reports_breaches(monkeypatch):
    from types import SimpleNamespace

    from engine.backtest import weekly

    cal = pd.bdate_range("2023-01-03", "2024-03-29")
    ctx = SimpleNamespace(calendar=cal, stop=date(2024, 3, 31))
    trials = [{"changes": v} for v in [{}, {weekly.POSITION_LIMIT: 0.06}, {MIN_SCORE: 65}, {MIN_SCORE: 70}]]
    summary = dict(trials=trials, best_stress=2, objective=OBJ, position_limit=0.12, slippage=0.001, stress_slippage=0.003)
    seen = []

    def replay(ctx, plans, settings, changes, calendar, stress):
        seen.append((changes, calendar[0], stress))
        value = 0.05 if calendar[0].month == 1 else -0.01
        return dict(start=str(calendar[0].date()), end=str(calendar[-1].date()), total_return=value, trades=21,
                    cagr=value, win_rate=0.5,
                    max_drawdown=-0.15 if stress < 0.005 else -0.18), {}

    monkeypatch.setattr(weekly, "replay", replay)
    stats = weekly.stability(ctx, {}, S, summary, [0.002, 0.005, 0.003])
    assert len(stats) == 12 and len(seen) == 24 and not any(v == {MIN_SCORE: 70} for v, _, _ in seen)
    assert {r["trial"] for r in stats} == {0, 1, 2}
    for r in stats:
        assert len(r["windows"]) == 2 and r["lowest_return"] == -0.01 and r["median_return"] == 0.02
        assert r["breaches"] == (2 if r["slippage"] == 0.005 else 0)
    assert len(weekly.stability(ctx, {}, S, {**summary, "best_stress": 1}, [])) == 4
    only_base = {**summary, "trials": trials[:1], "best_stress": None}
    assert {r["trial"] for r in weekly.stability(ctx, {}, S, only_base, [])} == {0}
    with pytest.raises(BacktestError, match="滑價"):
        weekly.stability(ctx, {}, S, only_base, [-0.001])
    assert summary["best_stress"] == 2 and trials[0]["changes"] == {}


def test_deep_stress_checks_every_eligible_candidate_before_ranking(monkeypatch):
    from types import SimpleNamespace

    from engine.backtest import weekly

    cal = pd.bdate_range("2023-01-03", "2024-03-29")
    ctx = SimpleNamespace(calendar=cal, stop=date(2024, 3, 31))
    metric = dict(start="2023-01-03", end="2024-03-29", total_return=0.35, cagr=0.25, max_drawdown=-0.13,
                  trades=60, win_rate=0.5)
    trials = [{"changes": {MIN_SCORE: i}, "metrics": metric, "stress": metric} for i in range(60, 65)]
    trials.append({"changes": {MIN_SCORE: 65}, "metrics": {**metric, "trades": 29}})
    summary = dict(trials=trials, passed=5, objective=OBJ, slippage=0.001, stress_slippage=0.003)
    seen = []

    def replay(ctx, plans, settings, changes, calendar=None, stress=None):
        score = changes[MIN_SCORE]
        seen.append((score, stress, calendar is None))
        row = dict(metric)
        if calendar is None:
            row.update(cagr={60: 0.40, 61: 0.30, 62: 0.18, 63: 0.20, 64: 0.20}[score])
            if score == 61 and stress == 0.005:
                row.update(trades=29)  # 完整區間有一次交易不足
        else:
            row.update(trades=10, start=str(calendar[0].date()), end=str(calendar[-1].date()))
            if score == 60 and stress == 0.002 and calendar[0].month == 4:
                row.update(max_drawdown=-0.16)  # 單一年度超標
        return row, {}

    monkeypatch.setattr(weekly, "replay", replay)
    audit = weekly.deep_stress(ctx, {}, S, summary, [0.005, 0.002, 0.003])
    assert audit["passed"] == 3 and audit["best"] == 3 and audit["periods"] == 2
    assert audit["slippages"] == [0.001, 0.002, 0.003, 0.005]
    assert [r["breaches"] for r in audit["results"]] == [1, 0, 0, 0, 0]
    assert [r["eligible"] for r in audit["results"]] == [False, False, True, True, True]
    assert all(len(r["windows"]) == 8 and len(r["full"]) == 4 for r in audit["results"])
    assert len(seen) == 5 * (8 + 2) and max(x[0] for x in seen) == 64
    assert "deep_stress" not in summary
    failed = {**summary, "trials": trials[:2], "passed": 2}
    assert weekly.deep_stress(ctx, {}, S, failed, [0.002, 0.005])["best"] is None
    with pytest.raises(BacktestError, match="滑價"):
        weekly.deep_stress(ctx, {}, S, summary, [1.0])
    ctx.stop = date(2023, 12, 30)
    with pytest.raises(BacktestError, match="四季"):
        weekly.deep_stress(ctx, {}, S, summary, [])


def test_delayed_publications_do_not_change_inputs_or_read_future_days(monkeypatch):
    from types import SimpleNamespace

    from engine.backtest import weekly
    from engine.tests.test_scoring import frames

    stock = frames("1111", 0.01)
    orig = stock.financials.copy()
    stock.financials = orig.tail(1).copy()
    before = stock.financials.iloc[0].published_date
    ctx = SimpleNamespace(calendar=pd.date_range(before, periods=15), frames={"1111": stock},
                          groups={}, shares={}, series={})

    class Planner:
        def __init__(self, settings, frames, groups, series, shares):
            self.fin = frames["1111"].financials

        def day(self, day):
            return (self.fin.published_date <= day).sum()

    monkeypatch.setattr(weekly, "Planner", Planner)
    plans = weekly.delayed_plans(ctx, S, 14)
    assert list(plans.values()) == [0] * 14 + [1]
    assert stock.financials.iloc[0].published_date == before


def test_reference_tests_do_not_rank_and_run_delay_only_at_worst_slippage(monkeypatch):
    from types import SimpleNamespace

    from engine.backtest import weekly

    cal = pd.bdate_range("2023-01-03", "2024-03-29")
    ctx = SimpleNamespace(calendar=cal, stop=date(2024, 3, 31))
    cfg = weekly.load_tune_config()["weekly"]
    summary = dict(objective=OBJ, slippage=0.001, stress_slippage=0.003, position_limit=0.12)
    delayed = []

    def replay(ctx, plans, settings, changes, calendar=None, stress=None, *, odd_quotes=None):
        draw = -0.15
        if plans == "late":
            assert calendar is None and stress == 0.005
            delayed.append(changes)
            draw = -0.16
        elif calendar is not None and calendar[0].month == 4 and stress == 0.002:
            draw = -0.17
        return dict(start="2023-01-03", end="2024-03-29", total_return=0.1, cagr=0.09,
                    max_drawdown=draw, trades=60, win_rate=0.5), {"odd_lots": {"sold": 3, "bought": 4}}

    monkeypatch.setattr(weekly, "delayed_plans", lambda ctx, settings, days: "late" if days == 14 else None)
    monkeypatch.setattr(weekly, "replay", replay)
    checks = weekly.reference_tests(ctx, {}, S, summary, cfg)
    assert "best" not in checks and "best" not in summary
    assert [row["limit"] for row in checks["rows"]] == [0.12, 0.06, 0.05]
    assert delayed[0] == {} and [r[MIN_SCORE] for r in delayed[1:]] == [70, 70]
    assert all(r["periods"] == 8 and r["breaches"] == 1 and r["rolling_worst"] == -0.17 for r in checks["rows"])
    assert all(r["delayed_drawdown"] == -0.16 and r["worst_drawdown"] == -0.15 for r in checks["rows"])
    data = {("A", cal[0].date()): object()}, {"expected": 1, "available": 1, "zero_volume": 0, "fingerprint": "0" * 16}
    extra = weekly.reference_tests(ctx, {}, S, summary, cfg, odd_data=data)
    odd = extra.pop("odd_lots")
    assert extra == checks and odd["expected"] == 1
    assert [r["limit"] for r in odd["rows"]] == [.12, .06, .05]
    assert all(r["standard"]["sold"] == 3 and r["delayed"]["metrics"]["max_drawdown"] == -.16 for r in odd["rows"])
    cfg["reference"]["entry_score"] = 50
    with pytest.raises(BacktestError, match="門檻"):
        weekly.reference_tests(ctx, {}, S, summary, cfg)


@pytest.mark.parametrize("winner", [None, 0, 2])
def test_weekly_summary_keeps_only_aggregates(winner):
    import json

    from engine.backtest.weekly import POSITION_LIMIT, status_detail

    metrics = dict(start="2023-01-03", end="2025-12-31", cagr=0.1, max_drawdown=-0.08, total_return=0.4,
                   trades=43, by_trigger={"sensitive": "private"})
    rows = [{"metrics": metrics, "stress": metrics, "changes": {POSITION_LIMIT: weight, MIN_SCORE: 65}}
            for weight in [0.12, 0.1, 0.08]]
    stability = [dict(trial=i, slippage=0.005, lowest_return=-0.03, worst_drawdown=-0.16, breaches=1,
                      name="private", windows=["private", "private"]) for i in range(3)]
    detail = status_detail(dict(trials=rows, slippage=0.001, stress_slippage=0.003, objective=OBJ, days=724,
                                max_holdings=10, position_limit=0.12, universe=100, best_stress=winner,
                                passed=int(winner is not None), warnings=["private"], capital=1234567,
                                fingerprint="abcde0123456789f", stability=stability,
                                folds=[dict(winner=0, baseline=metrics, selected=metrics)]))
    assert "private" not in json.dumps(detail) and "capital" not in detail
    assert detail["folds"][0]["winner"] == 0
    assert detail["baseline"]["trial"] == 0
    if winner is None:
        assert detail["candidate"] is None
    else:
        assert detail["candidate"]["trial"] == winner
        assert detail["candidate"]["limit"] == rows[winner]["changes"][POSITION_LIMIT]
    assert [r["trial"] for r in detail["stability"]] == ([0, 2] if winner == 2 else [0])
    assert detail["stability"][0]["periods"] == 2
