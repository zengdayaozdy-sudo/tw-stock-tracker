"""同市場、同日期、同單位的 CSV 備援。"""

import csv
import io
from datetime import timedelta

import httpx
import pytest

from engine.sources.archive import daily_archive, parse_daily
from engine.sources.common import SourceError
from engine.sources.daily_csv import daily_csv
from engine.tests.test_public_sources import DAY, exchange


def report(rows):
    stream = io.StringIO(newline="")
    csv.writer(stream, quoting=csv.QUOTE_ALL).writerows(rows)
    return stream.getvalue().encode("cp950")


def price_report(unit="(元,股)", count=200):
    rows = [["115年12月31日 每日收盤行情(全部)"], [unit],
            ["證券代號", "證券名稱", "開盤價", "最高價", "最低價", "收盤價", "成交股數", "成交金額", ""]]
    rows.extend([str(s), "範例", 10, 11, 9, 10, "1,000", "10,000", ""] for s in range(1100, 1100 + count))
    return '""漲跌價差"說明",\r\n'.encode("cp950") + report(rows)


@pytest.mark.parametrize("failure", ["transport", "stale", "incomplete", "html"])
def test_listed_report_keeps_query_for_csv_and_handles_preamble(failure):
    requests = []

    def get(req):
        requests.append(dict(req.url.params))
        if req.url.params["response"] == "csv":
            return httpx.Response(200, content=price_report())
        if failure == "transport":
            return httpx.Response(503)
        if failure == "html":
            return httpx.Response(200, text="<html>")
        return httpx.Response(200, json={"stat": "OK", "date": "20261230" if failure == "stale" else "20261231"})

    rows = daily_archive(exchange(get), "twse", "prices", DAY)
    assert len(rows) == 200 and rows[0]["date"] == DAY and rows[0]["volume"] == 1000
    assert rows[0]["stock_id"] == "1100" and rows[0]["turnover"] == 10_000
    assert requests == [{"date": "20261231", "type": "ALLBUT0999", "response": fmt} for fmt in ("json", "csv")]


@pytest.mark.parametrize("status", [401, 403, 429])
def test_no_csv_attempt_after_denial_or_rate_limit(status):
    calls = []

    def get(req):
        calls.append(req.url.params["response"])
        return httpx.Response(status)

    with pytest.raises(SourceError):
        daily_archive(exchange(get), "twse", "prices", DAY)
    assert calls == ["json"]


@pytest.mark.parametrize("raw", [
    price_report(unit="(元,張)"), price_report(count=199), price_report().replace(b"1101", b"1100"),
    price_report().replace(b"12", b"11", 1), price_report().replace(b'"10,000",', b"", 1), b"<html>",
])
def test_reject_wrong_units_partial_dates_and_duplicates(raw):
    with pytest.raises(SourceError):
        daily_csv(raw, "twse", "prices", DAY)


def test_csv_does_not_create_prices_from_volume_without_a_close():
    raw = price_report().replace(b'"10","11","9","10"', b'"--","--","--","--"', 1)
    records = parse_daily(daily_csv(raw, "twse", "prices", DAY), "twse", "prices", DAY)
    assert len(records) == 199 and all(r["stock_id"] != "1100" for r in records)


def test_no_second_attempt_on_unpublished_reports():
    attempts = []

    def get(req):
        attempts.append(req.url.params["response"])
        return httpx.Response(200, json={"stat": "很抱歉，沒有符合條件的資料!"})

    with pytest.raises(SourceError):
        daily_archive(exchange(get), "tpex", "prices", DAY)
    assert attempts == ["json"]


def institutions():
    groups = ["外資及陸資(不含外資自營商)", "外資自營商", "外資及陸資", "投信",
              "自營商(自行買賣)", "自營商(避險)", "自營商"]
    headers = [f"{group}-{k}股數" for group in groups for k in ("買進", "賣出", "買賣超")]
    values = [3, 2, 1, 1, 0, 1, 4, 2, 2, 0, 3, -3, 1, 0, 1, 4, 0, 4, 5, 0, 5, 3]
    return [["115年12月31日 三大法人日交易資訊"], ["代號", "名稱", *headers, "三大法人買賣超股數合計"],
            *[[str(s), "範例", *values] for s in range(1100, 1300)]]


def test_otc_institutions_csv_only_changes_response_type():
    requests = []

    def get(req):
        requests.append(dict(req.url.params))
        if req.url.params["response"] == "json":
            return httpx.Response(525)
        return httpx.Response(200, content=report(institutions()))

    rows = daily_archive(exchange(get), "tpex", "institutional", DAY)
    assert rows[0] == dict(stock_id="1100", date=DAY, foreign_net=1, trust_net=-3, dealer_net=5)
    assert requests == [{"date": "2026/12/31", "type": "Daily", "response": fmt} for fmt in ("json", "csv")]


@pytest.mark.parametrize("column", [2, 13, 22, 23])
def test_csv_institutional_rows_must_balance(column):
    data = institutions()
    data[2][column] += 1
    with pytest.raises(SourceError):
        daily_csv(report(data), "tpex", "institutional", DAY)


def test_ownership_has_rank_before_code_and_uses_only_same_day():
    rows = [["櫃檯買賣股票僑外資及陸資持股比例排行表"], ["資料日期:115/12/31"],
            ["排行", "代號", "名稱", "僑外資及陸資持股比率(E=C/A)"]]
    rows.extend([i, 1100 + i, "範例", "0%"] for i in range(200))
    payload = daily_csv(report(rows), "tpex", "shareholding", DAY)
    assert parse_daily(payload, "tpex", "shareholding", DAY)[0] == dict(stock_id="1100", date=DAY, foreign_holding_pct=0)
    with pytest.raises(SourceError):
        daily_csv(report(rows), "tpex", "shareholding", DAY - timedelta(days=1))
