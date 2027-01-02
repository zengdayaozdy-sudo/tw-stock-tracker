"""盤中零股交易必須與一般交易及盤後零股分開。"""

from datetime import timedelta

import httpx
import pytest

from engine.sources.common import SourceError
from engine.sources.odd_lots import daily_odd_lots, parse_odd_lots
from engine.tests.test_daily_csv import report
from engine.tests.test_public_sources import DAY, exchange

TWSE = ["證券代號", "證券名稱", "成交股數", "成交筆數", "成交金額", "當日第一次成交價",
        "當日最後一次成交價", "當日最高價", "當日最低價"]
TPEX = ["代號", "名稱", "最後成交價", "漲跌", "首筆成交價", "最高", "最低", "成交股數", "成交金額(元)", " 成交筆數 "]


def payload(market, count=1):
    if market == "twse":
        rows = [[str(1101+i), "甲", "1,200", "3", "12,040", "10.10", "10", "11", "9.9"] for i in range(count)]
        rows.append(["2317", "乙", "0", "0", "0", "-", "-", "-", "-"])
        return {"stat": "OK", "date": "20261231", "title": "115年12月31日 盤中零股交易行情單",
                "fields": TWSE.copy(), "data": rows}
    rows = [[str(1101+i), "甲", "10", "0.30", "10.10", "11", "9.9", "1,200", "12,040", "3"] for i in range(count)]
    rows.append(["2317", "乙", "0.00", "0.00", "0.00", "0.00", "0.00", "0", "0", "0"])
    return {"stat": "ok", "date": "20261231",
            "tables": [{"title": "盤中零股每日收盤行情", "fields": TPEX.copy(), "data": rows}]}


@pytest.mark.parametrize("market", ["twse", "tpex"])
def test_intraday_odd_lot_prices_volume_and_no_trade(market):
    raw = payload(market)
    assert parse_odd_lots(raw, market, DAY) == [
        dict(stock_id="1101", date=DAY, open=10.1, high=11, low=9.9, close=10, volume=1200, trades=3, turnover=12040),
        dict(stock_id="2317", date=DAY, open=None, high=None, low=None, close=None, volume=0, trades=0, turnover=0),
    ]
    with pytest.raises(SourceError, match="交易日"):
        parse_odd_lots(raw, market, DAY - timedelta(days=1))
    table = raw if market == "twse" else raw["tables"][0]
    table["data"].append(table["data"][0])
    with pytest.raises(SourceError, match="重複"):
        parse_odd_lots(raw, market, DAY)
    table["title"] = "盤後零股交易行情單"
    with pytest.raises(SourceError, match="報表"):
        parse_odd_lots(raw, market, DAY)


@pytest.mark.parametrize("i,j,bad", [(0, 2, "0.5"), (0, 3, 1), (0, 4, 14000), (0, 5, "-"),
                                     (0, 7, "9.9"), (0, 8, "12"), (1, 3, 1), (1, 6, "10"), (1, 6, "錯")])
def test_odd_lot_rejects_inconsistent_aggregate(i, j, bad):
    raw = payload("twse")
    raw["data"][i][j] = bad
    with pytest.raises(SourceError):
        parse_odd_lots(raw, "twse", DAY)


@pytest.mark.parametrize("market", ["twse", "tpex"])
@pytest.mark.parametrize("backup", [False, True])
def test_odd_lot_request_and_csv_fallback(market, backup):
    raw = payload(market, count=200)
    calls = []

    def response(req):
        fmt = req.url.params["response"]
        calls.append(fmt)
        assert req.url.params["date"] == ("20261231" if market == "twse" else "2026/12/31")
        assert req.url.path.endswith("/TWTC7U" if market == "twse" else "/oddQuote")
        if not backup:
            return httpx.Response(200, json=raw)
        if fmt == "json":
            return httpx.Response(200, json={**raw, "date": "20261230"})
        table = raw if market == "twse" else raw["tables"][0]
        rows = [[table["title"]]]
        if market == "tpex":
            rows.append(["資料日期:115/12/31"])
        return httpx.Response(200, content=report([*rows, table["fields"], *table["data"]]))

    assert daily_odd_lots(exchange(response), market, DAY) == parse_odd_lots(raw, market, DAY)
    assert calls == (["json", "csv"] if backup else ["json"])


def test_odd_lots_rejects_partial_table_and_stops_on_rate_limit():
    with pytest.raises(SourceError, match="資料量不足"):
        daily_odd_lots(exchange(lambda req: httpx.Response(200, json=payload("twse"))), "twse", DAY)
    calls = []

    def limited(req):
        calls.append(req.url.params["response"])
        return httpx.Response(429)

    with pytest.raises(SourceError):
        daily_odd_lots(exchange(limited), "tpex", DAY)
    assert calls == ["json"]
