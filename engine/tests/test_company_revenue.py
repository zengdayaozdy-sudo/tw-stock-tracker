"""單一公司補查月營收，核對幣別、期別、數值和避免覆寫。"""

import json
from datetime import date

import httpx
import pytest

from engine.pipeline import fill_month
from engine.repository import Repository
from engine.sources import statements
from engine.sources.common import SourceError
from engine.sources.statements import StatementUnavailable, company_revenue, parse_company_revenue
from engine.tests.test_public_sources import exchange
from engine.tests.test_repository import _stocks

MONTH = date(2024, 2, 1)
PUBLISHED = date(2024, 3, 10)


def _report(value="1,234"):
    return {"code": 200, "message": "查詢成功", "result": {
        "companyAbbreviation": "公司", "yymm": "11302", "marketKindName": "公開發行公司",
        "titles": [{"main": "項目", "sub": []}, {"main": "營業收入淨額", "sub": []}],
        "data": [["去年同期", "99"], ["本月", value], ["本年累計", "5,901"]]}}


@pytest.mark.parametrize(("amount", "total"), [("0", 0), ("-2,429,484", -2429484000), ("1,234", 1234000)])
def test_specific_period_and_units(amount, total):
    def handle(request):
        assert request.method == "POST"
        assert str(request.url) == "https://mops.twse.com.tw/mops/api/t05st10_ifrs"
        assert json.loads(request.content) == {"companyId": "2330", "dataType": "2", "year": "113",
                                               "month": "2", "subsidiaryCompanyId": ""}
        return httpx.Response(200, json=_report(amount))
    assert company_revenue(exchange(handle), "2330", MONTH) == {
        "stock_id": "2330", "period_type": "month", "period": "2024-02",
        "published_date": PUBLISHED, "metrics": {"revenue": total}}


@pytest.mark.parametrize("reverse", [False, True])
def test_foreign_currency_column(reverse):
    doc = _report()
    result = doc["result"]
    names = [{"main": "新台幣"}, {"main": "功能性貨幣(美元)"}]
    values = ["1,480,661", "46,138.00"]
    if reverse:
        names.reverse()
        values.reverse()
    result["titles"][1] = {"main": "合併營業收入淨額", "sub": names}
    result["data"] = [["本月", *values]]
    assert parse_company_revenue(doc, "6415", MONTH)["metrics"]["revenue"] == 1480661000
    result["titles"][1]["sub"] = [{"main": "功能性貨幣(美元)"}, {"main": "人民幣"}]
    with pytest.raises(SourceError):
        parse_company_revenue(doc, "6415", MONTH)


@pytest.mark.parametrize("bad", [None, "--", "1,2", "4.50", "NaN", "9,111萬", ""])
def test_unknown_values_not_zero(bad):
    with pytest.raises(SourceError):
        parse_company_revenue(_report(bad), "2330", MONTH)


@pytest.mark.parametrize(("key", "value"), [
    ("yymm", "11301"), ("companyId", "2317"), ("companyAbbreviation", ""),
    ("titles", []), ("data", [["本月", "12", "34"]]), ("data", [["本月", "12"], ["本月", "34"]]),
    ("data", [["本年累計", "34"]]),
])
def test_require_matching_document(key, value):
    report = _report()
    report["result"][key] = value
    with pytest.raises(SourceError):
        parse_company_revenue(report, "2330", MONTH)


@pytest.mark.parametrize(("code", "message"), [
    (406, "查無相符資料"), (500, "本項目對發行臺灣存託憑證之公司屬自願申報"),
])
def test_unavailable_is_distinct_from_api_failure(code, message):
    with pytest.raises(StatementUnavailable):
        parse_company_revenue({"code": code, "message": message, "result": None}, "2330", MONTH)
    with pytest.raises(SourceError) as failure:
        parse_company_revenue({"code": code, "message": "系統異常", "result": None}, "2330", MONTH)
    assert not isinstance(failure.value, StatementUnavailable)


def test_only_request_missing_after_publication_and_preserve_existing(conn, monkeypatch):
    repo = Repository(conn)
    _stocks(repo)
    calls = []
    markets = {"2317": "twse", "2330": "twse"}

    def handle(request):
        calls.append(json.loads(request.content)["companyId"])
        return httpx.Response(200, json=_report("-33"))

    def archive(*_):
        return [parse_company_revenue(_report(), "2317", MONTH)]

    ex = exchange(handle)
    monkeypatch.setattr(statements, "revenue_archive", archive)
    warnings = []
    assert fill_month(repo, ex, markets, MONTH, date(2024, 3, 9), warnings) == 0
    assert not calls
    assert fill_month(repo, ex, markets, MONTH, PUBLISHED, warnings) == 2
    assert fill_month(repo, ex, markets, MONTH, PUBLISHED, warnings) == 0
    assert calls == ["2330"]
    assert not warnings
    rows = conn.execute("SELECT stock_id,metrics->>'revenue' FROM financials ORDER BY stock_id").fetchall()
    assert rows == [("2317", "1234000"), ("2330", "-33000")]


def test_fallback_is_bounded_and_stops_at_failure(conn, monkeypatch):
    repo = Repository(conn)
    calls = []
    markets = {str(i): "twse" for i in range(1101, 1113)}
    monkeypatch.setattr(statements, "revenue_archive", lambda *_: [])

    def handle(request):
        calls.append(json.loads(request.content)["companyId"])
        return httpx.Response(200, json={"code": 406, "message": "查無相符資料", "result": None})

    warnings = []
    assert fill_month(repo, exchange(handle), markets, MONTH, PUBLISHED, warnings) == 0
    assert len(calls) == 4 and not any("讀取失敗" in s for s in warnings)
    assert fill_month(repo, exchange(handle), markets, MONTH, date(2024, 3, 11), warnings) == 0
    assert len(set(calls)) == 8

    def denied(request):
        calls.append(json.loads(request.content)["companyId"])
        return httpx.Response(403)

    assert fill_month(repo, exchange(denied), markets, MONTH, PUBLISHED, warnings) == 0
    assert len(calls) == 9 and any("個股月營收讀取失敗" in s for s in warnings)


def _following_body():
    return ("上市公司114年1月份營業收入統計表"
            "<tr><th>公司代號</th><th>公司名稱</th><th>當月營收</th><th>上月營收</th><th>去年當月營收</th></tr>"
            "<tr><td>2330</td><td>台積電</td><td>1,056</td><td>8,280</td><td>99</td></tr>").encode()


def test_previous_month_uses_later_publication_and_requires_matching_labels():
    doc = _following_body()
    row, = statements.parse_revenue_archive(doc, "twse", 2025, 1, previous=True)
    assert row["period"] == "2024-12"
    assert row["published_date"] == date(2025, 2, 10)
    assert row["metrics"] == {"revenue": 8280000}
    with pytest.raises(SourceError):
        statements.parse_revenue_archive(doc.replace("上月".encode(), b""), "twse", 2025, 1, previous=True)
    with pytest.raises(SourceError):
        statements.parse_revenue_archive(doc + doc.replace(b"8,280", b"2,000"), "twse", 2025, 1, previous=True)


def test_previous_month_cannot_be_used_before_published(conn, monkeypatch):
    repo = Repository(conn)
    _stocks(repo)
    calls = []

    def archive(_exchange, market, month, part, previous=False):
        if not previous:
            return []
        calls.append((month, part))
        return statements.parse_revenue_archive(_following_body(), market, month.year, month.month, previous=True)

    def unavailable(*_):
        raise StatementUnavailable("查無相符資料")

    monkeypatch.setattr(statements, "revenue_archive", archive)
    monkeypatch.setattr(statements, "company_revenue", unavailable)
    params = (repo, None, {"2330": "twse"}, date(2024, 12, 1))
    assert fill_month(*params, date(2025, 2, 9), []) == 0
    assert not calls
    assert fill_month(*params, date(2025, 2, 10), []) == 1
    assert calls == [(date(2025, 1, 1), 0)]
    assert conn.execute("SELECT period,published_date FROM financials").fetchone() == ("2024-12", date(2025, 2, 10))


def test_dr_without_disclosure_does_not_trigger_followup(conn, monkeypatch):
    def absent(*_):
        raise statements.VoluntaryDisclosure("自願申報")

    def archive(*_, previous=False):
        assert not previous
        return []

    monkeypatch.setattr(statements, "company_revenue", absent)
    monkeypatch.setattr(statements, "revenue_archive", archive)
    assert fill_month(Repository(conn), None, {"9103": "twse"}, MONTH, date(2025, 3, 10), []) == 0
