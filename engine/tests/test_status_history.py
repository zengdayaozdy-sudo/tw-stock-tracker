"""歷史交易限制與失敗隔離。"""

from datetime import date, timedelta

import httpx
import pytest

from engine.repository import Repository
from engine.sources.common import SourceError
from engine.sources.restrictions import Notice, parse_restrictions
from engine.status_history import SOURCES, day_flags, expand, fill, load, store, sync
from engine.tests.test_filters import _exchange
from engine.tests.test_public_sources import exchange
from engine.tests.test_repository import D, _stocks


def _twse():
    return {"stat": "OK", "title": "公布處置有價證券資訊 (115/11/01 至 115/11/30)",
            "fields": ["證券代號", "公布日期", "處置起迄時間", "處置內容"], "total": "3",
            "data": [["2330", "115/10/30", "115/11/02～115/11/09", ""],
                     ["2330", "115/10/30", "115/11/02～115/11/09", ""],
                     ["031123", "115/11/03", "115/11/04～115/11/16", ""]]}


def test_disposition_crosses_month_inclusive_and_dedup():
    def handle(req):
        assert req.url.params["querytype"] == "3"
        assert req.url.params["startDate"] == "20261101"
        assert req.url.params["endDate"] == "20261130"
        return httpx.Response(200, json=_twse())

    rows = exchange(handle).restrictions("twse", "disposition", D.replace(day=1), D.replace(day=30))
    assert rows == [Notice("2330", date(2026, 10, 30), date(2026, 11, 2), D)]
    days = [D + timedelta(days=n) for n in (-8, -7, 0, 1)]
    reports = expand(rows, "twse", "disposition", days)
    assert [day_flags(reports, day) for day in days] == [{}, {"2330": {"disposition"}}, {"2330": {"disposition"}}, {}]


def test_no_lookahead_for_late_publication():
    first = D - timedelta(days=1)
    notice = Notice("1234", D, first, D + timedelta(days=2))
    reports = expand([notice], "twse", "disposition", [first, D])
    assert not day_flags(reports, first)
    assert "1234" in day_flags(reports, D)


def test_attention_date_and_exchange():
    body = {"stat": "OK", "title": "公布注意有價證券資訊 (115年11月09日 至 115年11月09日 全部上市有價證券)",
            "fields": ["證券代號", "注意交易資訊", "日期"], "data": [["1234", "內容", "115.11.09"]]}
    assert parse_restrictions(body, "twse", "attention", D, D) == [Notice("1234", D, D, D)]
    with pytest.raises(SourceError):
        parse_restrictions(body, "tpex", "attention", D, D)
    body["data"][0][2] = "115.11.10"
    with pytest.raises(SourceError):
        parse_restrictions(body, "twse", "attention", D, D)


@pytest.mark.parametrize("change", ["date", "period", "status", "amount", "column", "blank"])
def test_reject_malformed(change):
    report = _twse()
    if change == "date":
        report["title"] = report["title"].replace("11/01", "10/01")
    elif change == "period":
        report["data"][0][2] = "115/10/01～115/10/30"
    elif change == "status":
        report["stat"] = "查詢失敗"
    elif change == "amount":
        report["total"] = 99
    elif change == "column":
        report["fields"][1] = "公告內容"
    elif change == "blank":
        report["data"] = []
    with pytest.raises(SourceError):
        parse_restrictions(report, "twse", "disposition", D.replace(day=1), D.replace(day=30))


def test_tpex_no_disposition_and_other_trading_conditions():
    tab = {"title": "上櫃處置有價證券", "fields": ["證券代號", "公布日期", "處置起訖時間", "處置內容"],
           "data": [["", "115/11/09", "", "本日無處置資料"]]}
    payload = {"stat": "ok", "date": "20261109~20261109", "tables": [tab]}
    assert parse_restrictions(payload, "tpex", "disposition", D, D) == []
    tab["data"][0][3] = "錯誤訊息"
    with pytest.raises(SourceError):
        parse_restrictions(payload, "tpex", "disposition", D, D)
    tab = {"title": "變更交易、分盤交易、管理股票與停止交易資訊", "fields": ["證券代號", "變更交易", "分盤交易"],
           "data": [["2067", "Ｙ", "Ｙ"], ["6767", "", "Ｙ"]], "totalCount": 2}
    payload = {"stat": "ok", "date": "20261109", "tables": [tab]}
    assert parse_restrictions(payload, "tpex", "full_delivery", D, D) == [Notice("2067", D, D, D)]
    with pytest.raises(ValueError):
        parse_restrictions(payload, "tpex", "full_delivery", D, D + timedelta(days=1))
    payload["date"] = "20261110"
    with pytest.raises(SourceError):
        parse_restrictions(payload, "tpex", "full_delivery", D, D)


def test_malformed_partial_update_preserves_existing_status(conn):
    repo = Repository(conn)
    _stocks(repo)
    repo.upsert_stocks([{"stock_id": "6488", "market": "tpex", "name": "環球晶"}])
    repo.set_status_flags({"2330": {"full_delivery", "attention"}, "6488": {"attention"}})
    ex = _exchange({"announcement/notice": [{"Code": "2317"}],
                    "TWT85U": [{"Code": "2317"}, {"unexpected": "2330"}]})
    found = ex.status_flags(D)
    assert ex.confirmed_status == {("twse", "attention")}
    assert found == {"2317": {"attention"}}
    repo.set_status_flags(found, confirmed=ex.confirmed_status)
    assert repo.stock_status(["2330", "2317", "6488"]) == {
        "2330": ["full_delivery"], "2317": ["attention"], "6488": ["attention"]}


class Alerts:
    def __init__(self, bad=None):
        self.calls = []
        self.bad = bad or set()

    def restrictions(self, market, kind, start, end):
        self.calls.append((market, kind, start, end))
        if (market, kind) in self.bad:
            raise SourceError("欄位錯誤")
        if market == "twse" and kind == "attention":
            return [Notice("2330", end, end, end)]
        return []


def test_six_snapshots_retry_empty_and_replay(conn):
    repo = Repository(conn)
    _stocks(repo)
    repo.set_status_flags({"2317": {"disposition"}})
    warnings = []
    status = sync(repo, Alerts({("twse", "disposition")}), D, warnings)
    assert status["status_reports"] == 5 and warnings
    assert repo.stock_status(["2317"])["2317"] == ["disposition"]
    assert sync(repo, Alerts(), D, [])["status_saved"] == 1
    assert sync(repo, Alerts(), D, [])["status_saved"] == 0
    assert repo.stock_status(["2317"])["2317"] == []
    assert len(load(conn, D, D)) == 6
    repo.set_status_flags({"2317": {"attention"}})
    assert repo.stock_status(["2317", "2330"], D) == {"2317": [], "2330": ["attention"]}


def test_replay_past_day_does_not_clear_newer_alerts(conn):
    repo = Repository(conn)
    _stocks(repo)
    repo.set_status_flags({"2317": {"full_delivery"}})
    repo.upsert("daily_prices", [{"stock_id": "2317", "date": D, "open": 1, "high": 1, "low": 1,
                                  "close": 1, "volume": 25, "turnover": 25}])
    sync(repo, Alerts(), D - timedelta(days=3), [])
    assert repo.stock_status(["2317", "2330"]) == {"2317": ["full_delivery"], "2330": []}


def test_backfill_resumes_and_uses_market_reports_once(conn):
    repo = Repository(conn)
    days = [D, D + timedelta(days=1)]
    for day in days:
        conn.execute("INSERT INTO market_series(series,date,value) VALUES ('taiex',%s,20000)", (day,))
    ex = Alerts()
    first = fill(repo, ex, *days, [], max_seconds=60, limit=3)
    assert 0 < first["status_pending"] < 12
    assert fill(repo, ex, *days, [], max_seconds=60)["status_pending"] == 0
    assert fill(repo, ex, *days, [], max_seconds=60)["status_requests"] == 0
    assert len(ex.calls) == 8  # 兩市場共四份公告、四份單日變更交易
    data = load(conn, *days)
    assert len(data) == 2 * len(SOURCES)
    assert store(repo, data) == 0


def test_confirmed_exclusions_keep_raw_records_and_all_sell_alerts(conn):
    from psycopg.types.json import Jsonb

    repo = Repository(conn)
    _stocks(repo)
    items = [{"stock_id": "2317"}, {"stock_id": "2330"}, {"stock_id": "2317", "kind": "watch"}]
    for sid in ("2330", "2317"):
        conn.execute("INSERT INTO watchlist(stock_id) VALUES (%s)", (sid,))
        for side in ("buy", "sell"):
            conn.execute("INSERT INTO signals(date,stock_id,horizon,side,triggers) VALUES (%s,%s,'long',%s,'{}')",
                         (D, sid, side))
    conn.execute("INSERT INTO daily_summaries(date,plan) VALUES (%s,%s)", (D, Jsonb({"entries": items, "holdings": items})))
    conn.execute("INSERT INTO job_logs(job,run_date,status,detail) VALUES ('signals',%s,'success',%s)",
                 (D, Jsonb({"setups": items, "blocked": list(reversed(items))})))
    repo.replace_flags(D, "liquidity", [{"stock_id": "2317", "kind": "exclude", "reason": "注意股",
                                          "detail": {"status": "attention"}},
                                         {"stock_id": "2317", "kind": "exclude", "reason": "成交量不足", "detail": {}}])
    reports = {(D, "twse", "attention"): ["2330"]}
    assert store(repo, reports) == 1
    assert [x["stock_id"] for x in repo.signals_on(D, "buy")] == ["2317"]
    assert len(repo.signals_on(D, "sell")) == 2
    assert {sid: [v["reason"] for v in flags] for sid, flags in repo.flags(D).items()} == {
        "2330": ["注意股"], "2317": ["成交量不足"]}
    summary = repo.daily_summary(D)
    assert summary["plan"] == {"entries": [items[0], items[2]], "holdings": items}
    job = repo.latest_job("signals", D)[1]
    assert job["setups"] == [items[0], items[2]] and job["blocked"] == [items[2], items[0]]
    assert conn.execute("SELECT count(*) FROM signals").fetchone() == (4,)
    assert conn.execute("SELECT plan->'entries' FROM daily_summaries").fetchone()[0] == items
    assert store(repo, reports, excluded=()) == 1
    assert len(repo.signals_on(D, "buy")) == 2
    assert repo.daily_summary(D)["plan"]["entries"] == items


def test_skip_closed_and_unavailable_days(conn):
    from engine.cli import _skip_without_prices
    from engine.joblog import job_run

    repo = Repository(conn)
    _stocks(repo)
    with job_run(conn, "liquidity", D) as run:
        assert _skip_without_prices(conn, D, run)
    assert repo.latest_job("liquidity", D)[0] == "skipped"
    repo.upsert("daily_prices", [{"stock_id": "2317", "date": D, "open": 1, "high": 1, "low": 1,
                                  "close": 1, "volume": 25, "turnover": 25}])
    with job_run(conn, "score", D) as run:
        assert not _skip_without_prices(conn, D, run)
    assert repo.latest_job("score", D)[0] == "success"
