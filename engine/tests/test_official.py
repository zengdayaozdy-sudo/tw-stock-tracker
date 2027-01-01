from datetime import date, timedelta
from types import SimpleNamespace

from engine.pipeline import refresh_chips, refresh_financials
from engine.repository import Repository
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
