"""公開資料介面的結構、交易日、金額與股數單位契約。全部離線執行。"""

from datetime import date, datetime
from types import SimpleNamespace

import httpx
import pytest

from engine.config import load_settings
from engine.sources.archive import daily_archive, parse_actions, parse_daily
from engine.sources.common import HttpClient, SourceError
from engine.sources.exchanges import ExchangeClient
from engine.sources.markets import (
    NY,
    missing_points,
    parse_bot,
    parse_nasdaq,
    parse_tx_archive,
    parse_tx_cycle,
    parse_yahoo,
    us_prices,
)
from engine.sources.statements import fetch_quarter, parse_report, parse_revenue_archive, quarter_row

DAY = date(2026, 12, 31)


def exchange(handler):
    return ExchangeClient(load_settings("free"), HttpClient(transport=httpx.MockTransport(handler), max_retries=0))


def xbrl(q=3, sid="2330", eps="46.75", rev="2,762,963,851", loss=False):
    end = {3: "0930", 4: "1231"}[q]
    ytd = f"From20250101To2025{end}"
    sign = 'sign="-"' if loss else ""
    facts = [f'<ix:nonNumeric name="tifrs-notes:{k}" contextRef="{ytd}">{v}</ix:nonNumeric>'
             for k, v in [("CompanyID", sid), ("Year", 2025), ("Quarter", q)]]
    for tag, value, ctx in [("Assets", 10000, "AsOf2025" + end), ("Liabilities", 1000, "AsOf2025" + end),
                            ("Equity", 9000, "AsOf2025" + end), ("Revenue", rev, ytd),
                            ("ProfitLoss", 300 if q == 4 else 250, ytd), ("BasicEarningsLossPerShare", eps, ytd),
                            ("Revenue", 999999, "From20240101To20240930"), ("Revenue", 1234, "From20250701To20250930"),
                            ("ProfitLoss", 123, "From20250701To20250930"),
                            ("BasicEarningsLossPerShare", "17.44", "From20250701To20250930")]:
        unit = 'unitRef="EarningsPerShare" scale="0"' if tag == "BasicEarningsLossPerShare" else 'unitRef="TWD" scale="3"'
        signed = sign if tag in ("ProfitLoss", "BasicEarningsLossPerShare") else ""
        facts.append(f'<ix:nonFraction name="ifrs-full:{tag}" contextRef="{ctx}" {unit} {signed}>{value}</ix:nonFraction>')
    return "".join(facts).encode()


def test_q3_amount_and_sign_and_date():
    row = quarter_row(parse_report(xbrl(loss=True), "2330", 2025, 3))
    assert row["metrics"]["Revenue"] == 1234000
    assert row["metrics"]["EPS"] == -17.44
    assert row["metrics"]["IncomeAfterTaxes"] == -123000
    assert row["published_date"] == date(2025, 11, 14)


def test_saved_html_has_lowercase_attribute_names_but_checks_identity_and_units():
    raw = (xbrl().replace(b"contextRef", b"contextref").replace(b"unitRef", b"unitref")
           .replace(b"ix:nonFraction", b"ix:nonfraction").replace(b"ix:nonNumeric", b"ix:nonnumeric"))
    ex = exchange(lambda request: httpx.Response(200, content=raw))
    assert fetch_quarter(ex, "2330", "2025Q3") == quarter_row(parse_report(xbrl(), "2330", 2025, 3))
    with pytest.raises(SourceError, match="公司代號"):
        parse_report(raw, "2331", 2025, 3)
    with pytest.raises(SourceError, match="資產負債表"):
        parse_report(raw.replace(b'unitref="TWD"', b'unitref="USD"'), "2330", 2025, 3)


def test_bank_pretax_separate_namespaces_do_not_hide_same_fact_conflicts():
    def fact(prefix, value):
        return (f'<ix:nonFraction name="{prefix}:ProfitLossBeforeTax" contextRef="From20250701To20250930" '
                f'unitRef="TWD" scale="3">{value}</ix:nonFraction>').encode()

    a = fact("ifrs-full", 815861)
    b = fact("tifrs-bsci-basi", 563857)
    for facts in [a + b, b + a]:
        assert parse_report(xbrl() + facts, "2330", 2025, 3).quarter["PreTaxIncome"] == 815861000
    with pytest.raises(SourceError, match="科目衝突"):
        parse_report(xbrl() + a + b + fact("ifrs-full", 123), "2330", 2025, 3)


def review_tag(value, context):
    return (f'<ix:nonNumeric name="tifrs-ar:ReviewAuditDate" contextRef="{context}" '
            f'xml:lang="zh" escape="true">{value}</ix:nonNumeric>').encode()


def test_late_review_delays_use_of_quarter_even_for_saved_html():
    facts = (review_tag("2025-11-26", "AsOf20251126") + review_tag("2025-11-12", "AsOf20251112")
             + review_tag("2025-11-26", "AsOf20251126"))
    for body in (facts, facts.replace(b"contextRef", b"contextref").replace(b"nonNumeric", b"nonnumeric")):
        report = parse_report(xbrl() + body, "2330", 2025, 3)
        row = quarter_row(report)
        assert row["published_date"] == date(2025, 11, 26)
        assert row["metrics"] == quarter_row(parse_report(xbrl(), "2330", 2025, 3))["metrics"]


@pytest.mark.parametrize("tag", [
    review_tag("2025-11-13", "AsOf20251113"),
    review_tag("2024-11-27", "AsOf20241127"),
    review_tag("2025-11-31", "AsOf20251131"),
    review_tag("2025-11-28", "AsOf20251127"),
    review_tag("2025-11-28", "AsOf20251128_member"),
    review_tag("2025-11-28", "AsOf20251128").replace(b"tifrs-ar:", b"other:"),
])
def test_early_or_unverified_review_does_not_change_availability(tag):
    assert quarter_row(parse_report(xbrl() + tag, "2330", 2025, 3))["published_date"] == date(2025, 11, 14)


def test_annual_difference_also_waits_for_revised_third_quarter():
    prev = parse_report(xbrl() + review_tag("2026-05-27", "AsOf20260527"), "2330", 2025, 3)
    annual = parse_report(xbrl(4, eps="66.26"), "2330", 2025, 4)
    row = quarter_row(annual, prev)
    assert row["metrics"]["EPS"] == 19.51
    assert row["published_date"] == date(2026, 5, 27)


def test_year_end_subtracts_flows_only():
    prev = parse_report(xbrl(3), "2330", 2025, 3)
    annual = parse_report(xbrl(4, eps="66.26", rev="3,809,054,272"), "2330", 2025, 4)
    with pytest.raises(SourceError):
        quarter_row(annual)
    row = quarter_row(annual, prev)
    assert row["metrics"]["EPS"] == 19.51
    assert row["metrics"]["Revenue"] == 1_046_090_421_000
    assert row["metrics"]["IncomeAfterTaxes"] == 50_000
    assert row["metrics"]["TotalAssets"] == 10_000_000
    assert row["published_date"] == date(2026, 3, 31)


@pytest.mark.parametrize("body", [xbrl(sid="2317"), xbrl(4), xbrl().replace(b">9000<", b">1000<"), b"error"])
def test_rejects_wrong_issuer_period_or_balance(body):
    with pytest.raises(SourceError):
        parse_report(body, "2330", 2025, 3)


@pytest.mark.parametrize("tag", ["tifrs-bsci-fh:NetIncomeLoss", "tifrs-bsci-basi:NetIncome"])
def test_financial_revenue_and_noncurrent_contract_liabilities_are_distinct(tag):
    body = xbrl() + (
        f'<ix:nonFraction name="{tag}" contextRef="From20250701To20250930" '
        'unitRef="TWD" scale="3">550</ix:nonFraction>'
        '<ix:nonFraction name="other:NetIncome" contextRef="From20250701To20250930" '
        'unitRef="TWD" scale="3">999</ix:nonFraction>'
        '<ix:nonFraction name="ifrs-full:NoncurrentContractLiabilities" contextRef="AsOf20250930" '
        'unitRef="TWD" scale="3">34</ix:nonFraction>'
    ).encode()
    metrics = quarter_row(parse_report(body, "2330", 2025, 3))["metrics"]
    assert metrics["NetRevenue"] == 550_000 and metrics["Revenue"] == 1_234_000
    assert metrics["IncomeAfterTaxes"] == 123_000
    assert metrics["ContractLiabilitiesNoncurrent"] == 34_000 and "ContractLiabilitiesCurrent" not in metrics


def test_individual_fallback_for_unconsolidated_issuer():
    calls = []

    def handler(request):
        calls.append(request.url.params["REPORT_ID"])
        assert request.url.host == "mopsov.twse.com.tw"
        return httpx.Response(200, content="檔案不存在!".encode("cp950") if calls[-1] == "C" else xbrl())

    row = fetch_quarter(exchange(handler), "2330", "2025Q3")
    assert row["metrics"]["Revenue"] == 1_234_000 and calls == ["C", "A"]


def test_mops_big5_table_and_period():
    body = ("上市公司115年11月份(累計與當月)營業收入統計表"
            "<tr align=right><td align=center>2330</td><td align=left>台積電</td>"
            "<td nowrap> 561,906,541</td>").encode("cp950")
    row, = parse_revenue_archive(body, "twse", 2026, 11)
    assert row["metrics"] == {"revenue": 561_906_541_000}
    with pytest.raises(SourceError):
        parse_revenue_archive(body, "tpex", 2026, 11)
    with pytest.raises(SourceError):
        parse_revenue_archive(body, "twse", 2026, 10)


def otc(fields, values):
    return {"stat": "ok", "date": "20261231", "tables": [{"fields": fields, "data": [values]}]}


def test_tpex_duplicate_headers_and_net_shares():
    sbl = otc(["股票代號", "當日餘額", "當日還券", "當日餘額"], ["6488", "102", "234", "3,450,000"])
    assert parse_daily(sbl, "tpex", "sbl", DAY)[0]["sbl_balance"] == 3450000
    fields = ["代號", "名稱"] + ["買進股數", "賣出股數", "買賣超股數"] * 7
    inst = otc(fields, ["6488", "環球晶"] + [v for i in range(7) for v in (0, 0, (i - 2) * 100)])
    row, = parse_daily(inst, "tpex", "institutional", DAY)
    assert (row["foreign_net"], row["trust_net"], row["dealer_net"]) == (-200, 100, 400)
    with pytest.raises(SourceError):
        parse_daily(sbl, "tpex", "sbl", date(2026, 12, 30))


def test_tpex_traded_shares_and_currency_are_exact():
    def handler(req):
        assert req.url.params["date"] == "2026/12/31"
        assert req.url.path.endswith("/dailyQuotes")
        return httpx.Response(200, json=otc(["代號", "收盤", "成交股數", "成交金額(元)"],
                                           ["6488", "55.7", "5,234,652", "345,234,789"]))

    row, = daily_archive(exchange(handler), "tpex", "prices", DAY)
    assert row["volume"] == 5234652 and row["turnover"] == 345234789


@pytest.mark.parametrize(("kind", "fields", "values", "expected"), [
    ("etf_split", ["恢復買賣日期", "ETF代號", "停止買賣前收盤價格", "恢復買賣參考價"],
     ["114/06/18", "0050", "188.65", "47.16"], ("split", 47.16)),
    ("capital_reduction", ["恢復買賣日期", "股票代號", "最後交易日之收盤價格", "減資恢復買賣開始日參考價格"],
     ["1150112", "8093", "13.00", "21.67"], ("capital_reduction", 21.67)),
    ("dividend", ["除權息日期", "代號", "除權息前收盤價", "除權息參考價"],
     ["115/12/01", "6488", "160", "150"], ("dividend", 150)),
])
def test_official_adjustments_and_date_bounds(kind, fields, values, expected):
    data = otc(fields, values)
    row, = parse_actions(data, kind, date(2025, 1, 1), DAY, {values[1]})
    assert (row["kind"], row["after_price"]) == expected
    assert not parse_actions(data, kind, DAY, DAY, {values[1]})


def test_bank_spot_quote_requires_two_sides_and_usd():
    raw = ("資料日期,幣別,匯率,現金,即期,匯率,現金,即期\n"
           "20261231,USD,本行買入,32,33.04,本行賣出,34,33.14\n"
           "20261230,USD,本行買入,32,33.04,本行賣出,34,--\n"
           "20261229,EUR,本行買入,36,37.04,本行賣出,38,37.14\n").encode("utf-8-sig")
    assert parse_bot(raw, DAY.replace(day=1)) == {DAY: 33.09}
    with pytest.raises(SourceError):
        parse_bot(b"", DAY.replace(day=1))


def test_tx_archive_requires_overlap_and_matching_net():
    body = "日期,外資台指期淨未平倉\n2026-12-31,-102910\n".encode("utf-8-sig")
    assert parse_tx_archive(body, {DAY: -102910}) == {DAY: -102910}
    for ref in ({}, {DAY: 102910}):
        with pytest.raises(SourceError):
            parse_tx_archive(body, ref)
    for extra in ("2026-12-31,-102910", "2026-12-30,3.2"):
        with pytest.raises(SourceError):
            parse_tx_archive(body + extra.encode(), {DAY: -102910})


def test_tx_cycle_dates_and_columns_must_match_both_series():
    prev = date(2026, 12, 30)
    raw = b'{"2026-12-31":[-5,1,2,12345.67],"2026-12-30":[0,1,-1,12000]}'
    index = {DAY: 12345.67, prev: 12000}
    assert parse_tx_cycle(raw, {DAY: -5}, index) == {DAY: -5, prev: 0}
    assert parse_tx_cycle(raw, {DAY: -5}, {DAY: 12345.67}) == {DAY: -5}
    assert parse_tx_cycle(raw.replace(b"[0,", b"[null,"), {DAY: -5}, index) == {DAY: -5}
    for invalid in (raw.replace(b"12000", b"12001"), raw.replace(b"12-30", b"12-31"),
                    raw.replace(b"[0,", b"[false,"), raw.replace(b"[0,", b"[1.5,"),
                    raw.replace(b"[0,", b"["), raw.replace(b"12-30", b"13-30"), b"<html>", b"[]"):
        with pytest.raises(SourceError):
            parse_tx_cycle(invalid, {DAY: -5}, index)
    for known in ({DAY: 5}, {}, {date(2026, 12, 29): -5}):
        with pytest.raises(SourceError):
            parse_tx_cycle(raw, known, index)


@pytest.mark.parametrize("csv_ok", [True, False])
def test_tx_cycle_only_fills_unresolved_days_after_official_and_csv(csv_ok):
    first = date(2026, 12, 29)
    prev = date(2026, 12, 30)
    idx = [(first, 11600), (prev, 12000), (DAY, 12345.67)]
    repo = SimpleNamespace(series=lambda name, *a: idx if name == "taiex" else [])
    calls = []

    def handler(req):
        calls.append(req.url.path.split("/")[-1])
        if req.url.host == "openapi.taifex.com.tw":
            return httpx.Response(200, json=[{
                "Date": "20261231", "ContractCode": "臺股期貨", "Item": "外資及陸資",
                "OpenInterest(Long)": "10", "OpenInterest(Short)": "15", "OpenInterest(Net)": "-5",
            }])
        if req.url.path.endswith(".csv"):
            csv_text = "日期,外資台指期淨未平倉\n2026-12-31,-5\n2026-12-30,0\n"
            return httpx.Response(200, content=csv_text.encode()) if csv_ok else httpx.Response(503)
        assert req.url.path.endswith("cycle_hist.json")
        return httpx.Response(200, json={
            "2026-12-31": [-5, 1, 2, 12345.67], "2026-12-30": [0, 2, 3, 12000],
            "2026-12-29": [-35, 1, 2, 11600], "2026-12-27": [-100, 1, 2, 11400],
        })

    warnings = []
    got = missing_points(repo, exchange(handler), "foreign_tx_oi", first, DAY, warnings)
    assert [(r["date"], r["value"]) for r in got] == [(first, -35), (prev, 0), (DAY, -5)]
    assert len(calls) == 3 and calls[1:] == ["chips_daily.csv", "cycle_hist.json"]
    assert len(warnings) == (0 if csv_ok else 1)


def test_usd_market_data_uses_nasdaq_close():
    data = {"data": {"symbol": "TSM", "totalRecords": 1, "tradesTable": {"rows": [
        {"date": "12/31/2026", "close": "$339.09"}]}}}
    assert parse_nasdaq(data, "TSM") == {DAY: 339.09}
    with pytest.raises(SourceError):
        parse_nasdaq(data, "SOX")


def test_us_data_fallback_uses_ny_calendar_and_not_adjusted_close():
    ts = int(datetime(2025, 7, 1, 16, tzinfo=NY).timestamp())
    payload = {"chart": {"result": [{"meta": {"symbol": "^SOX"}, "timestamp": [ts],
                                   "indicators": {"quote": [{"close": [8250]}], "adjclose": [{"adjclose": [500]}]}}]}}

    def handler(req):
        if req.url.host == "api.nasdaq.com":
            return httpx.Response(503)
        assert req.url.host == "query1.finance.yahoo.com"
        return httpx.Response(200, json=payload)

    assert us_prices(exchange(handler), "sox", date(2025, 7, 1), date(2025, 7, 2)) == {date(2025, 7, 1): 8250}
    with pytest.raises(SourceError):
        parse_yahoo(payload, "TSM")


def test_completed_tx_days_need_no_network():
    repo = SimpleNamespace(series=lambda *a: [(DAY, 100)])
    assert missing_points(repo, None, "foreign_tx_oi", DAY, DAY, []) == []


def test_announced_etf_suspension_stays_empty_without_retrying_or_hiding_other_gaps():
    days = [(date(2025, 6, d), 21000) for d in (11, 12, 13, 16, 17)]
    repo = SimpleNamespace(series=lambda series, a, b: days if series == "taiex" else [])
    warnings = []
    assert not missing_points(repo, None, "etf_0050", days[0][0], days[-1][0], warnings)
    assert not warnings
    days.append((date(2025, 6, 18), 21800))
    ex = SimpleNamespace(raw=lambda *args, **kwargs: {"stat": "未更新"})
    assert not missing_points(repo, ex, "etf_0050", days[0][0], days[-1][0], warnings)
    assert "1 個" in warnings[0] and "2025-06-18" in warnings[0]


def test_exclude_invalid_sbl_balance_but_keep_valid_issues():
    fields = ["股票代號", "當日餘額", "前日餘額", "當日賣出", "當日還券", "當日調整數額", "當日餘額"]
    payload = otc(fields, ["6488", 1, 45000, 3000, 18000, 1000, 31000])
    payload["tables"][0]["data"].append(["3105", 2, 4000, 0, 0, 0, 0])
    assert parse_daily(payload, "tpex", "sbl", DAY) == [
        {"stock_id": "6488", "date": DAY, "sbl_balance": 31000}]


def test_actions_fail_on_schema_change():
    payload = otc(["股票代號", "恢復買賣日期", "舊欄位"], ["2330", "115/12/31", 50])
    with pytest.raises(SourceError, match="欄位異動"):
        parse_actions(payload, "split", DAY, DAY, {"2330"})


def test_incomplete_nasdaq_period_falls_back_without_overwriting_primary():
    days = [date(2025, 7, 1), date(2025, 7, 10)]
    stamps = [int(datetime(d.year, d.month, d.day, 16, tzinfo=NY).timestamp()) for d in days]

    def handler(req):
        if req.url.host == "api.nasdaq.com":
            return httpx.Response(200, json={"data": {"symbol": "TSM", "tradesTable": {"rows": [
                {"date": "07/01/2025", "close": "$200.01"}]}}})
        return httpx.Response(200, json={"chart": {"result": [{"meta": {"symbol": "TSM"}, "timestamp": stamps,
                              "indicators": {"quote": [{"close": [200, 210]}]}}]}})

    assert us_prices(exchange(handler), "tsm_adr", *days) == {days[0]: 200.01, days[1]: 210}


def test_empty_yahoo_allows_sox_fred_fallback():
    def handler(req):
        if req.url.host == "api.nasdaq.com":
            return httpx.Response(503)
        if req.url.host == "query1.finance.yahoo.com":
            return httpx.Response(200, json={"chart": {"result": [{"meta": {"symbol": "^SOX"}, "timestamp": [],
                                      "indicators": {"quote": [{"close": []}]}}]}})
        assert req.url.host == "fred.stlouisfed.org"
        return httpx.Response(200, content=b"observation_date,NASDAQSOX\n2025-07-01,5345.12\n2025-07-02,.\n")

    assert us_prices(exchange(handler), "sox", date(2025, 7, 1), date(2025, 7, 2)) == {date(2025, 7, 1): 5345.12}
