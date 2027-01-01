"""回測與資料庫整合：執行、保留區間只能驗證一次、指紋可重現。"""

import dataclasses
from datetime import date

import pytest

from engine.backtest.runner import BacktestError, fingerprint, load_context, run_backtest
from engine.config import load_settings
from engine.repository import Repository
from engine.tests.test_scoring import AS_OF
from engine.tests.test_scoring_db import _insert


@pytest.fixture()
def repo(conn):
    r = Repository(conn)
    for i, (sid, drift, growth) in enumerate([("1111", 0.002, 0.02), ("2222", -0.001, 0.0), ("3333", 0.001, 0.01)]):
        _insert(r, sid, drift, i + 1, growth)
    prices = r.closes(["1111"], date(2000, 1, 1), AS_OF)
    r.upsert("market_series", [{"series": "taiex", "date": d, "value": 20000 * 1.0003 ** i}
                               for i, (_s, d, _c) in enumerate(prices)])
    with conn.cursor() as cur:
        cur.executemany("INSERT INTO watchlist (stock_id) VALUES (%s)", [("1111",), ("2222",), ("3333",)])
        cur.execute("INSERT INTO groups (name, kind) VALUES ('測試族群', 'custom') RETURNING group_id")
        gid = cur.fetchone()[0]
        cur.executemany("INSERT INTO group_members VALUES (%s, %s)", [(gid, s) for s in ("1111", "2222", "3333")])
    conn.commit()
    return r


def _settings():
    s = load_settings("free")
    return dataclasses.replace(s, backtest={**s.backtest, "start": "2025-11-03", "holdout_months": 3})


def test_extending_context_past_future_split_keeps_prior_prices_plans_and_trades(repo):
    from engine.backtest.runner import evaluate

    s = _settings()
    start, cutoff, ex_day = date(2026, 8, 3), date(2026, 9, 30), date(2026, 10, 1)
    repo.upsert("price_adjustments", [
        {"stock_id": sid, "date": ex_day, "kind": "split", "before_price": 200, "after_price": 50}
        for sid in ("1111", "2222", "3333")
    ])
    repo.conn.execute(
        "UPDATE daily_prices SET open=open/4, high=high/4, low=low/4, close=close/4 WHERE date >= %s", (ex_day,)
    )
    early, late = (load_context(s, repo, start, end) for end in (cutoff, AS_OF))
    for sid, frame in early.frames.items():
        prices = late.frames[sid].prices
        assert frame.prices.equals(prices.loc[:str(cutoff)])
        assert prices.loc[str(ex_day), "quote_scale"] == .25
    _, short, earlier_plans = evaluate(early, s)
    _, long, later_plans = evaluate(late, s)
    assert earlier_plans == {d: v for d, v in later_plans.items() if d <= cutoff}
    assert short["equity"] == long["equity"][:len(early.calendar)]
    assert short["trades"] == [t for t in long["trades"] if t["closed"] <= str(cutoff)]


def test_fingerprint_tracks_historical_revisions_only_through_cutoff(repo):
    settings = _settings()
    stop = date(2026, 8, 6)
    repo.upsert("financials", [{"stock_id": "1111", "period_type": "quarter", "period": "2026Q1",
                                "published_date": date(2026, 5, 15), "metrics": {"EPS": 1.5}}])

    def snapshot():
        return fingerprint(settings, load_context(settings, repo, date(2025, 11, 3), stop))

    original = snapshot()
    repo.upsert_chips([{"stock_id": "1111", "date": stop, "sbl_balance": 500}])
    chips = snapshot()
    assert chips != original
    repo.upsert_chips([{"stock_id": "1111", "date": stop, "sbl_balance": 501}])
    revised = snapshot()
    assert revised != chips
    repo.conn.execute("UPDATE financials SET metrics=metrics || jsonb_build_object('EPS',101) "
                      "WHERE stock_id='1111' AND period_type='quarter' AND published_date<=%s", (stop,))
    restated = snapshot()
    assert restated != revised
    repo.upsert("market_series", [{"series": "taiex", "date": stop, "value": 9999}])
    market = snapshot()
    assert market != restated
    repo.upsert_chips([{"stock_id": "1111", "date": AS_OF, "sbl_balance": 1000}])
    repo.upsert("price_adjustments", [{"stock_id": "0050", "kind": "split", "date": AS_OF,
                                       "before_price": 200, "after_price": 50}])
    assert snapshot() == market


def test_tune_run_is_reproducible(repo):
    a = run_backtest(_settings(), repo, "tune", end=AS_OF)
    b = run_backtest(_settings(), repo, "tune", end=AS_OF)
    assert a["fingerprint"] == b["fingerprint"]
    assert a["metrics"] == b["metrics"] and a["trades"] == b["trades"]
    assert a["metrics"]["end"] < "2026-08-07"                 # 調參區間不含最後 3 個月
    assert any("選擇偏差" in w for w in a["warnings"])
    with repo.conn.cursor() as cur:
        cur.execute("SELECT count(*), count(DISTINCT fingerprint) FROM backtest_runs WHERE period = 'tune'")
        assert cur.fetchone() == (2, 1)
    # 參數不同 → 指紋不同
    c = run_backtest(_settings(), repo, "tune", end=AS_OF, overrides={"risk.stop_loss.percent": "0.05"}, save=False)
    assert c["fingerprint"] != a["fingerprint"]


def test_holdout_only_once(repo):
    first = run_backtest(_settings(), repo, "holdout", end=AS_OF)
    assert first["metrics"]["start"] >= "2026-08-07"
    with pytest.raises(BacktestError, match="只能驗證一次"):
        run_backtest(_settings(), repo, "holdout", end=AS_OF)
    assert run_backtest(_settings(), repo, "holdout", end=AS_OF, force=True, save=False)["metrics"]


def test_weekly_read_only_uses_only_tuning_interval(repo, monkeypatch, tmp_path):
    import json

    from engine.backtest import weekly

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(weekly, "load_settings", _settings)
    cfg = weekly.load_tune_config()
    cfg["weekly"]["grid"] = {"scoring.selection.min_total": [60, 65]}
    monkeypatch.setattr(weekly, "load_tune_config", lambda: cfg)
    weekly.main()
    result = json.loads((tmp_path / "reports/weekly.json").read_text())
    assert len(result["trials"]) == 2 and len(result["folds"]) == 2
    assert result["trials"][0]["metrics"]["end"] < "2026-08-07"
    assert "review" not in result
    assert repo.conn.execute("SELECT count(*) FROM backtest_runs").fetchone()[0] == 0
    assert repo.conn.execute("SELECT count(*) FROM job_logs WHERE job='weekly_research'").fetchone()[0] == 0

    weekly.main(record=True)
    logs = repo.conn.execute(
        "SELECT run_date, status, detail, started_at, finished_at FROM job_logs WHERE job='weekly_research'"
    ).fetchall()
    assert len(logs) == 1
    day, status, detail, start, finish = logs[0]
    from zoneinfo import ZoneInfo

    assert day == start.astimezone(ZoneInfo("Asia/Taipei")).date() and status == "success" and finish >= start
    assert detail == weekly.status_detail(result)
    assert detail["trials"] == 2 and detail["stability"] == []
    assert repo.conn.execute("SELECT count(*) FROM backtest_runs").fetchone()[0] == 0
