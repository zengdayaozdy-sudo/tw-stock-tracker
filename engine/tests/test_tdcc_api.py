"""集保開放資料兩種格式的備援共用日期和持股級距檢查。"""

import csv
from datetime import date

import pytest

from engine.config import load_settings
from engine.sources.common import SourceError
from engine.sources.exchanges import ExchangeClient
from engine.sources.tdcc import HEADER, official_distribution, parse_distribution

DAY = date(2026, 12, 31)


def rows():
    return [dict(zip(HEADER, ["20261231", "2330  ", str(k), "1", "100", pct], strict=True))
            for k, pct in enumerate(["2.25", "1.99", "15.2", "56.33", "0", "100.00"], 12)]


class Service:
    def __init__(self, response):
        self.response = response
        self.seen = []

    def get_text(self, url):
        self.seen.append(url)
        if isinstance(self.response, str):
            return self.response
        raise SourceError("HTTP 503")

    def get_json(self, url):
        self.seen.append(url)
        return self.response


@pytest.mark.parametrize("mark", ["", "\ufeff"])
def test_collect_through_backup(mark):
    payload = rows()
    for row in payload:
        row[mark + HEADER[0]] = row.pop(HEADER[0])
    client = Service(payload)
    exchange = ExchangeClient(load_settings("free"), client)
    official_csv = ",".join(HEADER) + "\n" + "\n".join(",".join(r.values()) for r in rows())
    assert official_distribution(exchange) == parse_distribution(official_csv, 12) == [
        {"date": DAY, "stock_id": "2330", "major_holder_pct": 75.77}]
    assert client.seen == ["https://opendata.tdcc.com.tw/getOD.ashx?id=1-5",
                           "https://openapi.tdcc.com.tw/v1/opendata/1-5"]
    client = Service(official_csv)
    assert official_distribution(ExchangeClient(load_settings(), client))[0]["date"] == DAY
    assert len(client.seen) == 1


@pytest.mark.parametrize("bad", [None, {}, [], [1], [{}], rows()[:-1], rows() + rows()[:1],
                                  [{**rows()[0], "資料日期": "20261119"}, *rows()[1:]],
                                  [{**rows()[0], "股數": None}, *rows()[1:]],
                                  [{**rows()[0], "證券代號": "2382"}, *rows()[1:]],
                                  [{**rows()[0], "\ufeff資料日期": "20261231"}, *rows()[1:]]])
def test_malformed_json_fails_closed(bad):
    with pytest.raises(SourceError):
        official_distribution(ExchangeClient(load_settings(), Service(bad)))


@pytest.mark.parametrize("issue", [csv.Error("CSV"), SourceError("HTTP 403"), SourceError("HTTP 429")])
def test_retry_on_csv_error_but_not_on_denied_access(issue):
    class Invalid(Service):
        def get_text(self, url):
            raise issue

    service = Invalid(rows())
    exchange = ExchangeClient(load_settings(), service)
    if isinstance(issue, csv.Error):
        assert official_distribution(exchange)[0]["stock_id"] == "2330"
    else:
        with pytest.raises(SourceError):
            official_distribution(exchange)
        assert not service.seen
