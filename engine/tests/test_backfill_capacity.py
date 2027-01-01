"""交易所分批回補在暫停及跨日重跑時，只補缺少的欄位。"""

from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from engine.history import AUTO_KEY, backfill, pending_stocks
from engine.repository import Repository
from engine.sources.common import SourceError

D = date(2026, 12, 31)


@pytest.fixture
def seeded(conn, monkeypatch):
    repo = Repository(conn)
    repo.upsert_stocks([{"stock_id": sid, "name": sid, "market": "twse", "listed_date": D - timedelta(days=1)}
                        for sid in ["2330", "2317"]])
    repo.upsert("market_series", [{"date": d, "series": "taiex", "value": 20000} for d in (D - timedelta(days=1), D)])
    repo.upsert_chips([{"stock_id": "2330", "date": D, "foreign_net": 1000}])
    monkeypatch.setattr("engine.sources.archive.actions", lambda *a: [])
    return repo


def test_resumes_after_prices_cross_minimum(seeded, monkeypatch):
    repo, ids = seeded, ["2317", "2330"]
    assert pending_stocks(repo, ids, 1, 1) == ids[:1]
    calls, elapsed = [], [0]

    def download(exchange, market, key, day):
        calls.append((market, key, day))
        elapsed[0] += 1
        values = {"prices": dict(open=84, high=86, low=83, close=85, volume=500, turnover=42300),
                  "institutional": {"foreign_net": 42, "trust_net": 7},
                  "valuations": {"pb": 1.5}, "margin": {"margin_balance": 20}, "sbl": {"sbl_balance": 9},
                  "shareholding": {"foreign_holding_pct": 10}}
        return [{"stock_id": sid, "date": day, **values[key]} for sid in ids]

    monkeypatch.setattr("engine.history.time", SimpleNamespace(monotonic=lambda: elapsed[0]))
    monkeypatch.setattr("engine.sources.archive.daily_archive", download)
    result = backfill(repo, None, ids, 5, D, auto=True, max_seconds=1)
    assert result["pending"] > 0 and result["prices"] == 2
    assert pending_stocks(repo, ids, 1, 8) == ids
    assert backfill(repo, None, ids, 5, D + timedelta(days=1), auto=True)["pending"] == 0
    assert len(calls) == len(set(calls)) == 12
    assert not repo.setting(AUTO_KEY)
    assert pending_stocks(repo, ids, 1, 8) == []
    row = repo.conn.execute("SELECT foreign_net, trust_net, sbl_balance, foreign_holding_pct FROM chips "
                            "WHERE stock_id='2330' AND date=%s", (D,)).fetchone()
    assert row == (1000, 7, 9, 10)


def test_failed_tasks_are_retried(seeded, monkeypatch):
    calls = []

    def fail(exchange, market, key, day):
        calls.append(key)
        raise SourceError("上游暫停")

    monkeypatch.setattr("engine.sources.archive.daily_archive", fail)
    result = backfill(seeded, None, ["2330"], 1, D, auto=True)
    assert result["warning_count"] == len(calls) == 4
    assert len(seeded.setting(AUTO_KEY)["retry"]) == 4
    monkeypatch.setattr("engine.sources.archive.daily_archive", lambda *args: [])
    assert not backfill(seeded, None, ["2330"], 1, D, auto=True)["pending"]


def test_backfill_repairs_partial_ohlc_and_yield_once(seeded, monkeypatch):
    repo = seeded
    repo.upsert("daily_prices", [dict(stock_id="2330", date=D, close=85, volume=500)])
    repo.upsert("valuations", [dict(stock_id="2330", date=D, pe=None, pb=1.5)])
    requests = []

    def daily(exchange, market, key, day):
        if day != D or key not in ("prices", "valuations"):
            return []
        requests.append(key)
        data = (dict(open=84, high=86, low=83, close=85, volume=500, turnover=42300)
                if key == "prices" else dict(pe=None, pb=1.5, dividend_yield=0))
        return [dict(stock_id="2330", date=D, **data)]

    monkeypatch.setattr("engine.sources.archive.daily_archive", daily)
    first = backfill(repo, None, ["2330"], 5, D)
    assert first["prices"] == first["valuations"] == 1
    assert not backfill(repo, None, ["2330"], 5, D)["pending"]
    assert requests == ["prices", "valuations"]
    row = repo.conn.execute("SELECT open,high,low,close,volume,turnover,pe,pb,dividend_yield FROM daily_prices "
                            "JOIN valuations USING(stock_id,date) WHERE stock_id='2330' AND date=%s", (D,)).fetchone()
    assert row == (84, 86, 83, 85, 500, 42300, None, 1.5, 0)


def test_backfill_refuses_mixed_or_invalid_prices_and_valuations(seeded, monkeypatch):
    repo = seeded
    repo.upsert("daily_prices", [dict(stock_id="2330", date=D, high=90)])
    repo.upsert("valuations", [dict(stock_id="2330", date=D, pb=1.5)])

    def daily(exchange, market, key, day):
        if day != D:
            return []
        if key == "prices":
            return [dict(stock_id=sid, date=D, open=84, high=86, low=lo, close=85, volume=500, turnover=42300)
                    for sid, lo in [("2330", 83), ("2317", 88)]]
        return [dict(stock_id="2330", date=D, pb=3, dividend_yield=7)] if key == "valuations" else []

    monkeypatch.setattr("engine.sources.archive.daily_archive", daily)
    result = backfill(repo, None, ["2330", "2317"], 5, D)
    assert result["warning_count"] >= 2
    assert not repo.closes(["2330", "2317"], D, D)
    assert repo.conn.execute("SELECT pb,dividend_yield FROM valuations").fetchall() == [(1.5, None)]


def test_valuation_without_price_neither_blocks_quote_nor_gets_mixed(seeded, monkeypatch):
    repo = seeded
    repo.upsert("valuations", [dict(stock_id="2330", date=D, pb=1.5),
                               dict(stock_id="2317", date=D, pb=1, dividend_yield=0)])

    def daily(exchange, market, key, day):
        if day != D:
            return []
        if key == "prices":
            return [dict(stock_id="2330", date=D, open=84, high=86, low=83, close=85, volume=500, turnover=42300)]
        return [dict(stock_id=sid, date=D, pb=2, dividend_yield=7)
                for sid in ("2330", "2317")] if key == "valuations" else []

    monkeypatch.setattr("engine.sources.archive.daily_archive", daily)
    result = backfill(repo, None, ["2330", "2317"], 5, D)
    assert result["prices"] == 1 and result["warning_count"] == 1
    assert repo.conn.execute("SELECT pb,dividend_yield FROM valuations ORDER BY stock_id").fetchall() == [
        (1, 0), (1.5, None)]


def test_partial_report_repair_preserves_values_and_dates(seeded):
    row = {"stock_id": "2330", "period_type": "quarter", "period": "2026Q3", "published_date": D,
           "metrics": {"EPS": 9.1, "TotalAssets": None, "old": 42}}
    seeded.upsert("financials", [row])
    seeded.upsert("financials", [{**row, "published_date": D - timedelta(days=3),
                                  "metrics": {"EPS": 9.9, "TotalAssets": 50000}}], missing_only=True)
    assert not seeded.financials_as_of("2330", D - timedelta(days=1), "quarter")
    assert seeded.financials_as_of("2330", D, "quarter")[0]["metrics"] == {"EPS": 9.1, "TotalAssets": 50000, "old": 42}


def test_screen_fetches_only_the_missing_day_for_two_issuers(monkeypatch):
    from engine.history import screen_prices

    days = [D - timedelta(days=i) for i in reversed(range(300))]
    ids = ["2317", "2330", "6488"]
    calls = []
    db_rows = [(sid, day, 99) for sid in ids for day in days[-240:] if day != days[-2] or sid == "6488"]
    repo = SimpleNamespace(stock_markets=lambda ids: {"2317": "twse", "2330": "twse", "6488": "tpex"},
                           listing_dates=lambda ids: {}, closes=lambda *args: db_rows,
                           series=lambda *args: [(d, 1) for d in days])

    def daily(ex, board, key, day):
        calls.append((board, key, day))
        return [{"stock_id": sid, "close": 88} for sid in ids]

    monkeypatch.setattr("engine.sources.archive.daily_archive", daily)
    prices, warnings = screen_prices(repo, None, ids, days[0], D, lambda msg: None)
    assert not warnings and calls == [("twse", "prices", days[-2])]
    assert all(len(prices[s]) == 240 for s in ids)
    assert prices["6488"][days[-2]] == 99 and prices["2330"][days[-2]] == 88

    def fail(*args):
        raise SourceError("日報無回應")

    monkeypatch.setattr("engine.sources.archive.daily_archive", fail)
    prices, warnings = screen_prices(repo, None, ids, days[0], D, lambda msg: None)
    assert set(prices) == {"6488"} and len(warnings) == 1


def test_financial_alias_preserves_existing_bank_profit(seeded):
    from engine.pipeline import missing_financials

    row = {"stock_id": "2330", "period_type": "quarter", "period": "2026Q3", "published_date": D,
           "metrics": {"EPS": 1, "IncomeAfterTax": 85}}
    seeded.upsert("financials", [row])
    seeded.upsert("financials", [{**row, "metrics": {"EPS": 2, "IncomeAfterTaxes": 84, "TotalAssets": 5000}}],
                  missing_only=True)
    assert not missing_financials(seeded, ["2330"], "quarter", "2026Q3")
    assert seeded.financials_as_of("2330", D, "quarter")[0]["metrics"] == {
        "EPS": 1, "IncomeAfterTax": 85, "TotalAssets": 5000}


def test_partial_quarter_preserves_existing_aliases_including_zero(seeded):
    base = {"stock_id": "2330", "period_type": "quarter", "period": "2026Q3", "published_date": D}
    old = {"OperatingRevenue": 134, "OperatingCosts": 77, "CurrentContractLiabilities": 0,
           "TotalEquity": 12, "TotalLiabilities": None}
    new = {"Revenue": 120, "CostOfGoodsSold": 68, "ContractLiabilitiesCurrent": 77,
           "Equity": 14, "Liabilities": 31, "EPS": 3}
    seeded.upsert("financials", [{**base, "metrics": old}])
    for _ in range(2):
        seeded.upsert("financials", [{**base, "metrics": new, "published_date": D - timedelta(days=1)}],
                      missing_only=True)
    row, = seeded.financials_as_of("2330", D, "quarter")
    assert row["published_date"] == D
    assert row["metrics"] == {"OperatingRevenue": 134, "OperatingCosts": 77, "CurrentContractLiabilities": 0,
                              "TotalEquity": 12, "Liabilities": 31, "EPS": 3}


def test_new_watchlist_with_market_prices_still_needs_reports(seeded):
    repo = seeded
    dates = [D - timedelta(days=i * 2) for i in range(240)]
    repo.conn.execute("UPDATE stocks SET listed_date=%s WHERE stock_id='2330'", (dates[-1],))
    repo.upsert("daily_prices", [{"stock_id": "2330", "date": day, "close": 15} for day in dates])
    assert pending_stocks(repo, ["2330"], 240, 8) == ["2330"]
    repo.upsert("financials", [{"stock_id": "2330", "period_type": kind, "period": p,
                               "published_date": dates[-1], "metrics": {"EPS": 7, "revenue": 100}}
                              for kind, p in [("month", "2025-07"), ("quarter", "2025Q2")]])
    assert not pending_stocks(repo, ["2330"], 240, 8)


def test_prelisting_quotes_do_not_satisfy_a_new_listing(seeded):
    seeded.upsert("daily_prices", [{"stock_id": "2330", "date": D - timedelta(days=10), "close": 60}])
    assert pending_stocks(seeded, ["2330"], 1, 8) == ["2330"]
    seeded.upsert("daily_prices", [{"stock_id": "2330", "date": D, "close": 100}])
    assert not pending_stocks(seeded, ["2330"], 1, 8)


def test_screen_never_requests_the_days_before_listing(seeded, monkeypatch):
    from engine.history import screen_prices

    days = [D - timedelta(days=i) for i in (3, 2, 1, 0)]
    seeded.upsert("market_series", [{"date": day, "series": "taiex", "value": 20000} for day in days])
    calls = []

    def daily(ex, board, key, day):
        calls.append(day)
        return [{"stock_id": "2330", "date": day, "close": 100}]

    monkeypatch.setattr("engine.sources.archive.daily_archive", daily)
    prices, warnings = screen_prices(seeded, None, ["2330"], days[0], D, lambda msg: None, need=4)
    assert not warnings and calls == [D, days[-2]]
    assert set(prices["2330"]) == set(days[-2:])
