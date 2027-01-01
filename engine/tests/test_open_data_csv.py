"""交易所連線失敗時，官方開放資料 CSV 必須通過同一套欄位與期間核對。"""

from datetime import date

import pytest

from engine.config import load_settings
from engine.sources.common import SourceError
from engine.sources.exchanges import ExchangeClient
from engine.sources.official import monthly_revenue


class CsvOnly:
    def get_json(self, url):
        raise SourceError("HTTP 503")

    def get_bytes(self, url):
        code = "2330" if url.endswith("_L.csv") else "6488"
        if "t187ap03_" in url:
            field = "上市日期" if code == "2330" else "上櫃日期"
            text = (f"出表日期,公司代號,公司簡稱,產業別,實收資本額,普通股每股面額,{field}\n"
                    f'1131217,{code},測試,24,"1,200,000",新台幣 10.0000元,1040101\n')
        else:
            assert "t187ap05_" in url
            text = ("出表日期,公司代號,資料年月,營業收入-當月營收,產業別,"
                    "營業收入-去年同月增減(%),累計營業收入-前期比較增減(%)\n"
                    f'1131217,{code},11311,"56,780",半導體業,1.12,1.35\n')
        return text.encode("utf-8-sig")


def test_fallback_company_and_revenue():
    ex = ExchangeClient(load_settings("free"), CsvOnly())
    stocks = ex.companies()
    assert [(s["stock_id"], s["market"]) for s in stocks] == [("2330", "twse"), ("6488", "tpex")]
    assert all(s["shares"] == 120000 and s["listed_date"] == date(2015, 1, 1) for s in stocks)
    assert [r["month_yoy"] for r in ex.month_revenue()] == [1.12, 1.12]
    month = monthly_revenue(ex, date(2024, 12, 18), "2024-11")
    assert set(month) == {"2330", "6488"}
    assert month["2330"]["metrics"] == {"revenue": 56780000}
    assert month["6488"]["published_date"] == date(2024, 12, 17)
    assert not monthly_revenue(ex, date(2024, 12, 16), "2024-11")
    assert not monthly_revenue(ex, date(2024, 12, 18), "2024-10")


@pytest.mark.parametrize("change", [
    lambda s: s.replace("上市日期", "上櫃日期"),
    lambda s: s.replace("公司簡稱", "公司代號"),
    lambda s: s.replace("1131217", "29991217"),
    lambda s: s + s.splitlines()[1],
    lambda s: s + s.splitlines()[1].replace("2330", "1234").replace("1131217", "1131216"),
    lambda s: s.splitlines()[0],
])
def test_fallback_invalid_headers_dates_or_duplicates_fail_closed(change, monkeypatch):
    ex = ExchangeClient(load_settings("free"), CsvOnly())
    read = ex.http.get_bytes
    monkeypatch.setattr(ex.http, "get_bytes", lambda url: change(read(url).decode()).encode())
    with pytest.raises(SourceError):
        ex.companies()
