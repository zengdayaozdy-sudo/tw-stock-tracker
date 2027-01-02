"""上櫃當日備援、部分缺欄及整個市場的成交缺口。"""

from datetime import timedelta

import httpx
import pytest

from engine.pipeline import missing_market_dates, refresh_chips, repair_recent_reports
from engine.repository import Repository
from engine.sources.common import SourceError
from engine.tests.test_public_sources import DAY, exchange, otc


def price(sid, day):
    return dict(stock_id=sid, date=day, open=99, high=102, low=95, close=100, volume=50000, turnover=5000000)


def listed(conn):
    repo = Repository(conn)
    repo.upsert_stocks([dict(stock_id=sid, name=sid, market=market)
                        for market, ids in (("twse", ["2330", "2317"]), ("tpex", ["6488", "3105", "3293"]))
                        for sid in ids])
    return repo


def test_missing_board_recovery_does_not_expand_normal_universe(conn, monkeypatch):
    repo = listed(conn)
    monkeypatch.setattr("engine.pipeline.MIN_MARKET_ROWS", 4)
    before = DAY - timedelta(days=1)
    ids = ["2330", "6488"]
    repo.upsert("daily_prices", [price(sid, before) for sid in ["2330", "2317", "6488"]])
    # 沒有全市場行情基準，不能把單一新增個股視為整批遺失。
    assert not missing_market_dates(repo, ids, DAY)
    repo.upsert("daily_prices", [price(sid, DAY) for sid in ["2330", "2317", "6488", "3105"]])
    conn.execute("UPDATE stocks SET listed_date=%s WHERE stock_id='3293'", (DAY,))
    loss = missing_market_dates(repo, ids, DAY)
    assert loss == {"tpex": [before], "twse": []}
    repo.upsert("valuations", [dict(stock_id=sid, date=before, pe=5, pb=1, dividend_yield=0) for sid in ids])
    repo.upsert_chips([dict(stock_id=sid, date=before, foreign_net=0, trust_net=0, dealer_net=-15,
                           margin_balance=0, short_balance=0, foreign_holding_pct=20, sbl_balance=5) for sid in ids])
    calls = []

    def read(ex, market, key, day):
        calls.append((day, market, key))
        data = {"prices": price("3105", day), "valuations": dict(pe=10, pb=2, dividend_yield=0),
                "institutional": dict(foreign_net=20, trust_net=0, dealer_net=10),
                "margin": dict(margin_balance=3, short_balance=0), "shareholding": dict(foreign_holding_pct=0),
                "sbl": dict(sbl_balance=234)}
        return [dict(data[key], stock_id=sid, date=day) for sid in ("3105", "3293", "6488", "2317")]

    monkeypatch.setattr("engine.sources.archive.daily_archive", read)
    warnings = []
    result = repair_recent_reports(repo, None, ids, DAY, warnings, loss)
    assert list(result.values()) == [1, 1, 1, 1]
    repo.upsert_chips([dict(stock_id=sid, date=DAY, foreign_holding_pct=1, sbl_balance=0) for sid in ids])
    extras = refresh_chips(repo, None, ids, DAY, warnings, loss)
    assert extras["sbl_market_extra"] == extras["shareholding_market_extra"] == 1
    assert not warnings
    assert len(calls) == 6 and all((d, m) == (before, "tpex") for d, m, _ in calls)
    assert conn.execute("SELECT p.close,v.pb,c.foreign_net,c.margin_balance,c.foreign_holding_pct,c.sbl_balance "
                        "FROM daily_prices p JOIN valuations v USING(stock_id,date) JOIN chips c USING(stock_id,date) "
                        "WHERE p.stock_id='3105' AND p.date=%s", (before,)).fetchone() == (100, 2, 20, 3, 0, 234)
    assert conn.execute("SELECT count(*) FROM daily_prices WHERE stock_id='3293'").fetchone()[0] == 0
    assert conn.execute("SELECT dealer_net FROM chips WHERE stock_id='6488' AND date=%s", (before,)).fetchone()[0] == -15
    assert not any(missing_market_dates(repo, ids, DAY).values())
    assert not any(repair_recent_reports(repo, None, ids, DAY, warnings).values())
    assert not any(refresh_chips(repo, None, ids, DAY, warnings).values())
    assert len(calls) == 6


@pytest.mark.parametrize("backup_failure", [False, True])
def test_partial_foreign_snapshot_preserves_rows_and_existing_fields(conn, monkeypatch, backup_failure):
    repo = listed(conn)
    repo.upsert("daily_prices", [price(sid, DAY) for sid in ["2330", "6488", "3105", "3293"]])
    repo.upsert_chips([dict(stock_id=sid, date=DAY, sbl_balance=900) for sid in ["6488", "3105", "3293"]])
    calls = []

    def row(sid, pct, day=DAY):
        return dict(stock_id=sid, date=day, foreign_holding_pct=pct)

    def current(ex, market, day):
        calls.append(market)
        return [row("6488", 0), row("3293", 13), row("2330", 50), row("3105", 20, day-timedelta(days=1))]

    def backup(ex, market, key, day):
        calls.append(key)
        if backup_failure:
            raise SourceError("無回應")
        return [row("3105", 14), row("6488", 29)]

    monkeypatch.setattr("engine.sources.official.foreign_holdings", current)
    monkeypatch.setattr("engine.sources.archive.daily_archive", backup)
    warnings = []
    counts = refresh_chips(repo, None, ["6488", "3105"], DAY, warnings)
    assert calls == ["tpex", "shareholding"]
    assert counts["shareholding_market_extra"] == 1
    assert counts["shareholding"] == (1 if backup_failure else 2)
    assert bool(warnings) == backup_failure
    result = dict(conn.execute("SELECT stock_id,foreign_holding_pct FROM chips"))
    assert result == {"6488": 0, "3293": 13, "3105": None if backup_failure else 14}
    assert not conn.execute("SELECT 1 FROM chips WHERE sbl_balance IS DISTINCT FROM 900").fetchone()
    if not backup_failure:
        assert not any(refresh_chips(repo, None, ["6488", "3105"], DAY, warnings).values())
        assert len(calls) == 2


@pytest.mark.parametrize(("key", "fields", "row", "field", "value"), [
    ("prices", ["代號", "名稱", "開盤", "最高", "最低", "收盤", "成交股數", "成交金額(元)"],
     ["6488", "環球晶", 100, 110, 90, 105, "10,000", "1,010,000"], "turnover", 1010000),
    ("valuations", ["股票代號", "本益比", "股價淨值比", "殖利率(%)"], ["6488", "-", 3, 0], "dividend_yield", 0),
    ("institutional", ["代號"] + ["買賣超股數"] * 7, ["6488", -14, 0, -14, 0, 3, 2, 5], "dealer_net", 5),
    ("margin", ["代號", "資餘額", "券餘額"], ["6488", 250, 0], "short_balance", 0),
    ("sbl", ["股票代號", "當日餘額", "當日還券", "當日餘額"], ["6488", 999, 0, 30000], "sbl_balance", 30000),
])
@pytest.mark.parametrize("failed", [False, True])
def test_tpex_uses_dated_reports_after_failure_or_lag(key, fields, row, field, value, failed):
    calls = []

    def get(req):
        calls.append(req.url.path)
        if "/openapi/" in req.url.path:
            if failed:
                return httpx.Response(503)
            return httpx.Response(200, json=[{"Date": "1151230", "SecuritiesCompanyCode": "6488"}])
        assert req.url.params["date"] == "2026/12/31"
        if key == "institutional":
            assert req.url.params["type"] == "Daily"
        return httpx.Response(200, json=otc(fields, row))

    raw, fixed = exchange(get)._tpex_daily(key, DAY)
    assert len(calls) == 2 and not raw
    assert len(fixed) == 1 and fixed[0]["stock_id"] == "6488" and fixed[0]["date"] == DAY
    assert fixed[0][field] == value
    if key in ("margin", "prices"):
        assert fixed[0]["market"] == "tpex"
    if key == "prices":
        assert fixed[0]["name"] == "環球晶"


@pytest.mark.parametrize("kind", ["wrong_day", "duplicate", "bad_ohlc", "missing_name"])
def test_tpex_rejects_unverified_replacement_without_redating_source(kind):
    lagged = [{"Date": "1151230", "SecuritiesCompanyCode": "6488", "Close": 54}]

    def get(req):
        if "/openapi/" in req.url.path:
            return httpx.Response(200, json=lagged)
        report = otc(["代號", "名稱", "開盤", "最高", "最低", "收盤", "成交股數", "成交金額(元)"],
                     ["6488", "環球晶", 100, 110, 90, 105, 1000, 103000])
        data = report["tables"][0]["data"]
        if kind == "wrong_day":
            report["date"] = "20261230"
        elif kind == "duplicate":
            data.append(data[0])
        elif kind == "bad_ohlc":
            data[0][5] = 130
        else:
            data[0][1] = ""
        return httpx.Response(200, json=report)

    raw, fixed = exchange(get)._tpex_daily("prices", DAY)
    assert raw == lagged and not fixed


@pytest.mark.parametrize("status", [200, 429, 403])
def test_tpex_current_data_and_request_limits_do_not_trigger_more_calls(status):
    calls = []

    def get(req):
        calls.append(req.url.path)
        return httpx.Response(status, json=[{"Date": "1151231", "SecuritiesCompanyCode": "6488"}])

    if status == 200:
        current, report = exchange(get)._tpex_daily("prices", DAY)
        assert len(current) == 1 and not report
    else:
        with pytest.raises(SourceError):
            exchange(get)._tpex_daily("prices", DAY)
    assert len(calls) == 1
