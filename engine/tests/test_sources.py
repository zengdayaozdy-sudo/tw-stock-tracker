from datetime import date

import httpx
import pytest

from engine.sources.common import HttpClient, SourceError, parse_tw_date, to_number
from engine.sources.exchanges import _is_common_stock, _table
from engine.sources.statements import revenue_published_date


def test_to_number():
    assert to_number("1,234.5") == 1234.5
    assert to_number("+3.2") == 3.2
    assert to_number("--") is None
    assert to_number("") is None
    assert to_number(5) == 5.0


def test_parse_tw_date():
    assert parse_tw_date("1141107") == date(2025, 11, 7)
    assert parse_tw_date("114/11/07") == date(2025, 11, 7)
    assert parse_tw_date("2025-11-07") == date(2025, 11, 7)
    assert parse_tw_date("abc") is None


def test_common_stock_filter():
    assert _is_common_stock("2330")
    assert not _is_common_stock("0050")
    assert not _is_common_stock("2330A")
    assert not _is_common_stock("03001P")


def test_table_conversion():
    payload = {"fields": ["證券代號", "投信買賣超股數"], "data": [["2330", "1,000"]]}
    assert _table(payload) == [{"證券代號": "2330", "投信買賣超股數": "1,000"}]


def test_http_retries_then_succeeds():
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        if calls["n"] < 3:
            return httpx.Response(503)
        return httpx.Response(200, json={"ok": True})

    slept = []
    client = HttpClient(transport=httpx.MockTransport(handler), sleep=slept.append, backoff_base=1)
    assert client.get_json("https://example.test/x") == {"ok": True}
    assert slept == [1, 2]


def test_http_gives_up():
    client = HttpClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(500)), sleep=lambda s: None, max_retries=2
    )
    with pytest.raises(SourceError):
        client.get_json("https://example.test/x")


def test_http_permanent_refusal_does_not_loop():
    sleeps = []
    client = HttpClient(transport=httpx.MockTransport(lambda r: httpx.Response(403)), sleep=sleeps.append)
    with pytest.raises(SourceError):
        client.get_bytes("https://example.test/x")
    assert not sleeps


def test_december_revenue_rolls_year():
    assert revenue_published_date(2025, 12) == date(2026, 1, 10)


def test_bad_numbers_and_dates_are_missing():
    assert parse_tw_date("115年12月1日") == date(2026, 12, 1)
    assert parse_tw_date("115/02/30") is None
    assert to_number("NaN") is None and to_number("Infinity") is None
