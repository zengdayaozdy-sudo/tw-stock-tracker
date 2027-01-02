"""官方法人說明會的月表範圍、人工優先與跨月撤回檢查。"""

from datetime import date
from urllib.parse import parse_qs

import httpx
import pytest

from engine.config import load_settings
from engine.filters.runner import refresh_events
from engine.repository import Repository
from engine.sources.common import SourceError
from engine.sources.conferences import parse_conferences
from engine.tests.test_public_sources import exchange

JAN = date(2027, 1, 1)
DAY = date(2027, 1, 6)
EMPTY = "<html><title>公開資訊觀測站</title><body><h4><font color='red'>查無資料</font></h4></body></html>"


def meeting(code="2330", dt="116/01/06", clock="14:00", note="線上舉辦"):
    row = [code, "公司", dt, clock, "線上", "摘要", "", "", "", "", note, ""]
    return "<tr data-type='body'>" + "".join(f"<td>{c}</td>" for c in row) + "</tr>"


def report(*rows, kind="sii"):
    titles = ("公司代號", "公司名稱", "召開法人說明會日期", "召開法人說明會時間", "召開法人說明會地點", "法人說明會擇要訊息")
    head = "".join(f"<th><b>{k}</b></th>" for k in titles)
    return (f"<input name='TYPEK' value='{kind}'><table id='myTable'><tr>{head}</tr>"
            "<tr><th>中文檔案</th><th>英文檔案</th></tr>" + "".join(rows) + "</table>")


def test_official_form_and_cross_month_schedule():
    def request(r):
        assert r.method == "POST" and r.url.path == "/mops/web/ajax_t100sb02_1"
        assert parse_qs(r.content.decode(), keep_blank_values=True) == {
            "step": ["1"], "firstin": ["ture"], "off": ["1"], "TYPEK": ["otc"],
            "year": ["116"], "month": ["01"], "co_id": [""]}
        data = report(meeting(dt="115/12/30 至 116/01/06"), meeting(), meeting(), meeting(code="910123"),
                      meeting(clock="09:30", dt="116/01/06 至 116/01/08"), meeting(note="因故取消", clock="11:30"),
                      kind="otc")
        return httpx.Response(200, text=data)
    assert exchange(request).conferences("tpex", JAN) == [
        {"stock_id": "2330", "date": DAY, "event_type": "法說會",
         "note": "公開資訊觀測站　09:30 起至 2027/01/08、14:00"}]


@pytest.mark.parametrize("html", [
    "查無資料", "FOR SECURITY REASONS", report(meeting(), kind="otc"), report(meeting())[:-8],
    report(meeting(dt="115/01/06")), report(meeting(dt="116/02/10")), report(meeting(dt="116/01/06 至 116/01/04")),
    report(meeting(clock="24:00")), report(meeting(clock="13:60")), report(meeting(code="")),
    report(meeting()).replace("公司代號", "其他代號"), report(meeting(), "<tr><td>欄數錯誤</td></tr>"),
    report(meeting(), meeting(dt="116/02/29")), report(meeting()).replace("data-type", "data-unknown"),
])
def test_rejects_unverified_reports(html):
    with pytest.raises(SourceError):
        parse_conferences(html, "twse", JAN)


def test_genuine_empty_and_denial():
    assert not parse_conferences(EMPTY, "tpex", JAN)
    seen = []

    def denied(r):
        seen.append(r.url)
        return httpx.Response(429)

    with pytest.raises(SourceError, match="429"):
        exchange(denied).conferences("twse", JAN)
    assert len(seen) == 1


def test_market_refresh_and_manual_priority(conn):
    repo = Repository(conn)
    repo.upsert_stocks([{"stock_id": s, "name": s, "market": m} for s, m in
                        (("2330", "twse"), ("2303", "twse"), ("6488", "tpex"))])
    manual = {"stock_id": "2303", "date": DAY, "event_type": "法說會", "note": "人工登錄", "source": "manual"}
    repo.upsert("events", [manual])
    assert repo.upsert("events", [{**manual, "note": "不能覆蓋", "source": "auto"}]) == 0
    meetings = parse_conferences(report(meeting(), meeting("2303"), meeting("6488"), meeting("9999")), "twse", JAN)
    assert repo.sync_conferences("twse", JAN, meetings, JAN) == (1, 0)
    assert repo.sync_conferences("twse", JAN, meetings, JAN) == (0, 0)
    assert repo.sync_conferences("twse", JAN, [], JAN) == (0, 0)
    assert repo.sync_conferences("tpex", JAN, [dict(meetings[0], stock_id="6488")], JAN) == (1, 0)
    # 未知代號不能把同市場已確認的行程刪掉。
    assert repo.sync_conferences("twse", JAN, [dict(meetings[0], stock_id="9999")], JAN) == (0, 0)
    later = parse_conferences(report(meeting(dt="116/01/09")), "twse", JAN)
    assert repo.sync_conferences("twse", JAN, later, JAN) == (1, 1)
    assert repo.sync_conferences("twse", JAN, meetings, date(2027, 1, 10)) == (1, 0)
    with pytest.raises(ValueError):
        repo.sync_conferences("twse", date(2027, 2, 1), later, JAN)
    with conn.cursor() as cur:
        cur.execute("SELECT stock_id,date,note FROM events ORDER BY stock_id,date")
        assert cur.fetchall() == [("2303", DAY, "人工登錄"), ("2330", DAY, "公開資訊觀測站　14:00"),
                                  ("2330", date(2027, 1, 9), "公開資訊觀測站　14:00"),
                                  ("6488", DAY, "公開資訊觀測站　14:00")]


def test_cross_year_and_bad_source(conn):
    class Source:
        def ex_dividend_events(self):
            return []

        def shareholder_meetings(self):
            return []

        def conferences(self, market, month):
            calls.append((market, month))
            if len(calls) == 1:
                raise SourceError("結構錯誤")
            if len(calls) == 3:
                raise SourceError("拒絕")
            return []

    calls = []
    dec = date(2026, 12, 1)
    result = refresh_events(load_settings("free"), Repository(conn), Source(), date(2026, 12, 31))
    assert calls == [("twse", dec), ("tpex", dec), ("twse", JAN)]
    assert len(result["errors"]) == 2 and result["events"] == result["withdrawn"] == 0
