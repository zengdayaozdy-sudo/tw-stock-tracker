from datetime import date, timedelta
from types import SimpleNamespace

from engine.pipeline import refresh_chips, refresh_financials, repair_recent_reports
from engine.repository import Repository
from engine.sources.common import SourceError
from engine.sources.markets import missing_points
from engine.sources.official import foreign_holdings, market_points, monthly_revenue
from engine.tests.test_repository import _stocks

D = date(2026, 12, 21)


def test_monthly_revenue_units_period_and_publication():
    row = {"stock_id": "2330", "period": "11511", "issued": D, "revenue": 500}
    exchange = SimpleNamespace(month_revenue=lambda: [row, {**row, "stock_id": "2317", "period": "11510"}])
    assert not monthly_revenue(exchange, D - timedelta(days=1), "2026-11")
    result = monthly_revenue(exchange, D, "2026-11")
    assert set(result) == {"2330"}
    assert result["2330"]["metrics"]["revenue"] == 500000
    assert result["2330"]["published_date"] == D


def test_refresh_falls_back_for_uncovered_only(conn, monkeypatch):
    repo = Repository(conn)
    _stocks(repo)
    repo.upsert("financials", [{"stock_id": sid, "period": "2026-10", "period_type": "month",
                               "published_date": date(2026, 11, 10), "metrics": {"revenue": 10}}
                              for sid in ("2330", "2317")])
    ex = SimpleNamespace(month_revenue=lambda: [{"stock_id": "2330", "period": "11511", "issued": D, "revenue": 500}])

    def history(ex, m, month, part):
        return [{"stock_id": sid, "period": "2026-11", "period_type": "month",
                 "published_date": date(2026, 12, 10), "metrics": {"revenue": 30000}} for sid in ("2330", "2317")]

    monkeypatch.setattr("engine.sources.statements.revenue_archive", history)
    refresh_financials(repo, ex, ["2330", "2317"], D, [])
    assert repo.latest_period("2330", "month") == "2026-11"
    assert repo.financials_as_of("2330", D, "month")[-1]["metrics"]["revenue"] == 500000
    assert repo.financials_as_of("2317", D, "month")[-1]["metrics"]["revenue"] == 30000


def test_recent_gaps_are_filled_once(conn, monkeypatch):
    repo = Repository(conn)
    _stocks(repo)
    before = D - timedelta(days=3)
    repo.upsert("daily_prices", [{"stock_id": "2330", "date": d, "close": 100} for d in (D, before)])
    repo.upsert_chips([{"stock_id": "2330", "date": D, "foreign_holding_pct": 60, "sbl_balance": 100},
                       {"stock_id": "2330", "date": before, "sbl_balance": 1234}])
    calls = []

    def daily(ex, market, key, day):
        calls.append((market, key, day))
        return [{"stock_id": "2330", "date": day, "foreign_holding_pct": 65}]

    monkeypatch.setattr("engine.sources.archive.daily_archive", daily)
    assert refresh_chips(repo, None, ["2330"], D, [])["shareholding"] == 1
    assert refresh_chips(repo, None, ["2330"], D, [])["shareholding"] == 0
    assert calls == [("twse", "shareholding", before)]


def test_recent_reports_recover_missing_day_and_partial_chips(conn, monkeypatch):
    repo = Repository(conn)
    _stocks(repo)
    before = D - timedelta(days=3)
    ids = ["2330", "2317"]
    repo.upsert("market_series", [{"series": "taiex", "date": d, "value": 20000}
                                  for d in (D - timedelta(days=11), before, D)])
    repo.upsert_chips([{"stock_id": "2330", "date": before, "margin_balance": 3}])
    calls = []

    def daily(ex, market, key, day):
        assert market == "twse" and day == before
        calls.append(key)
        values = {"prices": dict(open=50, close=51, low=49, high=51, volume=200, turnover=10000),
                  "valuations": dict(pe=None, pb=1, dividend_yield=0),
                  "institutional": dict(foreign_net=-3, trust_net=3, dealer_net=0),
                  "margin": dict(margin_balance=42, short_balance=0)}
        return [{"stock_id": sid, "date": before, **values[key]} for sid in ids]

    monkeypatch.setattr("engine.sources.archive.daily_archive", daily)
    counts = repair_recent_reports(repo, None, ids, D, [])
    assert list(counts.values()) == [2, 2, 2, 2]
    assert conn.execute("SELECT margin_balance,short_balance,foreign_net,dividend_yield FROM chips "
                        "JOIN valuations USING(stock_id,date) WHERE stock_id='2330'").fetchone() == (3, 0, -3, 0)
    assert not any(repair_recent_reports(repo, None, ids, D, []).values())
    assert calls == ["prices", "valuations", "institutional", "margin"]


def test_recent_reports_exclude_suspensions_and_prelisting_and_reject_conflicts(conn, monkeypatch):
    repo = Repository(conn)
    _stocks(repo)
    day = D - timedelta(days=3)
    conn.execute("UPDATE stocks SET listed_date=%s WHERE stock_id='2317'", (D,))
    repo.upsert("daily_prices", [{"stock_id": "2330", "date": day, "high": 52}])
    repo.upsert("market_series", [{"date": day, "series": "taiex", "value": 1000}])
    calls = []

    def daily(ex, market, key, d):
        calls.append((key, d))
        return [dict(stock_id=sid, date=day, high=51, open=50, close=49, low=48, volume=200, turnover=10000)
                for sid in ("2330", "2317")] if len(calls) == 1 else []

    monkeypatch.setattr("engine.sources.archive.daily_archive", daily)
    warnings = []
    for _ in range(2):
        assert not any(repair_recent_reports(repo, None, ["2330", "2317"], D, warnings).values())
    assert calls == [("prices", day)] * 2 and len(warnings) == 1
    assert not repo.closes(["2330", "2317"], day, D)
    assert repo.count_rows("chips", day) == 0


def test_recent_report_interruption_leaves_gap_for_retry(conn, monkeypatch):
    repo = Repository(conn)
    _stocks(repo)
    repo.upsert("market_series", [{"series": "taiex", "date": D - timedelta(days=n), "value": 1000}
                                  for n in (3, 4, 5, 6)])
    calls = []

    def unavailable(ex, market, key, d):
        calls.append(d)
        raise SourceError("報表暫停服務")

    monkeypatch.setattr("engine.sources.archive.daily_archive", unavailable)
    warnings = []
    assert not any(repair_recent_reports(repo, None, ["2330"], D, warnings).values())
    assert calls == [D - timedelta(days=n) for n in (3, 4, 5)]
    assert "保留缺口" in warnings[-1]


def test_recent_valuation_repairs_only_compatible_rows(conn, monkeypatch):
    repo = Repository(conn)
    _stocks(repo)
    day = D - timedelta(days=3)
    ids = ["2317", "2330"]
    repo.upsert("daily_prices", [dict(stock_id=s, date=day, open=50, high=52, low=49, close=51,
                                      volume=500, turnover=25500) for s in ids])
    repo.upsert("valuations", [dict(stock_id=s, date=day, pe=None, pb=1.5) for s in ids])

    def daily(ex, market, key, d):
        return [dict(stock_id=s, date=day, pe=None, pb=pb, dividend_yield=0)
                for s, pb in zip(ids, [1.5, 3], strict=True)] if key == "valuations" else []

    monkeypatch.setattr("engine.sources.archive.daily_archive", daily)
    warnings = []
    assert repair_recent_reports(repo, None, ids, D, warnings)["valuations_history"] == 1
    assert len(warnings) == 1 and "估值與已存欄位不一致" in warnings[0]
    assert conn.execute("SELECT pb,dividend_yield FROM valuations ORDER BY stock_id").fetchall() == [
        (1.5, 0), (1.5, None)]


def test_holdings_require_actual_date_and_valid_percentage():
    data = {"twse": {"date": "20261221", "stat": "OK", "fields": ["證券代號", "全體外資及陸資持股比率"],
                     "data": [["2330", 0], ["2317", 123]]},
            "tpex": [{"Date": "1151221", "SecuritiesCompanyCode": "8455", "PercentageOfSharesOC/FMIHeld": "87.78%"}]}
    ex = SimpleNamespace(raw=lambda market, *a, **kw: data[market])
    for market, value in [("twse", 0), ("tpex", 87.78)]:
        assert [r["foreign_holding_pct"] for r in foreign_holdings(ex, market, D)] == [value]
        assert not foreign_holdings(ex, market, D - timedelta(days=1))


def test_futures_check_net_and_etf_coverage():
    oi = {"Date": "20261221", "ContractCode": "臺股期貨", "Item": "外資及陸資",
          "OpenInterest(Long)": "50", "OpenInterest(Short)": "120", "OpenInterest(Net)": "-70"}
    etf = {"title": "115年12月 0050 元大台灣50", "stat": "OK", "fields": ["日期", "收盤價"],
           "data": [["115/12/21", "99.9"], ["115/12/22", "200"]]}
    ex = SimpleNamespace(raw=lambda market, *a, **kw: [oi] if market == "taifex" else etf)
    assert market_points(ex, "foreign_tx_oi", {D})[0]["value"] == -70
    oi["OpenInterest(Net)"] = "70"
    assert not market_points(ex, "foreign_tx_oi", {D})
    points = market_points(ex, "etf_0050", {D})
    assert len(points) == 1 and points[0]["value"] == 99.9
    days = [(D, 123)]
    repo = SimpleNamespace(series=lambda name, *a: days if name == "taiex" else [])
    assert missing_points(repo, ex, "etf_0050", D, D, []) == points
    days.append((D - timedelta(days=3), 120))
    warnings = []
    assert missing_points(repo, ex, "etf_0050", D - timedelta(days=3), D, warnings) == points
    assert warnings and "1 個台股交易日" in warnings[0]
