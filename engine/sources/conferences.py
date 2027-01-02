"""公開資訊觀測站 t100sb02_1 法人說明會一覽表。只保存排程，沒有公告時間的表格不供歷史評分。"""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import date, timedelta
from html import unescape

from engine.sources.common import SourceError, parse_tw_date

_MARKETS = {"twse": "sii", "tpex": "otc"}
_HEADERS = ["公司代號", "公司名稱", "召開法人說明會日期", "召開法人說明會時間", "召開法人說明會地點", "法人說明會擇要訊息"]
_UNAVAILABLE = re.compile("取消|不克參加|撤銷|停辦|延期|延後|另行通知")


def conference_form(market: str, month: date) -> dict[str, str]:
    """欄位與官方表單一致。月份必須補零，第一頁的 firstin 原值即為 ture。"""
    if month.day != 1 or market not in _MARKETS:
        raise ValueError("需指定上市或上櫃及資料月份的第一天")
    return {"step": "1", "firstin": "ture", "off": "1", "TYPEK": _MARKETS[market],
            "year": str(month.year - 1911), "month": f"{month.month:02d}", "co_id": ""}


def _text(html: str) -> str:
    return " ".join(unescape(re.sub(r"<[^>]*>", " ", html)).split())


def parse_conferences(html: str, market: str, month: date) -> list[dict]:
    """只取當月開始的場次。跨月資料也會在次月表重複出現。"""
    kind = conference_form(market, month)["TYPEK"]
    if re.search(r"FOR SECURITY|拒絕|驗證碼|太過頻繁|無法呈現", html, re.I):
        raise SourceError("公開資訊觀測站拒絕法說會查詢")
    if ("公開資訊觀測站" in html and re.search(r"<h4\b[^>]*>\s*<font\b[^>]*>查無資料</font>\s*</h4>", html)
            and "<table" not in html and "</html>" in html):
        return []
    if not re.search(rf"""name=['"]TYPEK['"]\s+value=['"]{kind}['"]""", html):
        raise SourceError("法說會一覽表市場不符")
    table = re.search(r"""<table\b[^>]*\bid=['"]myTable['"][^>]*>(.*?)</table>""", html, re.S | re.I)
    if not table:
        raise SourceError("法說會一覽表不完整")
    body = table[1]
    heads = [_text(h) for h in re.findall(r"<th\b[^>]*>(.*?)</th>", body, re.S | re.I)]
    rows = re.findall(r"""<tr\b[^>]*\bdata-type=['"]body['"][^>]*>(.*?)</tr>""", body, re.S | re.I)
    if (heads[:6] != _HEADERS or not rows or len(rows) + 2 != len(re.findall(r"<tr\b", body, re.I))
            or len(rows) * 12 != len(re.findall(r"<td\b", body, re.I))):
        raise SourceError("法說會欄位或筆數不符")
    following = (month + timedelta(days=31)).replace(day=1)
    slots: dict[tuple[str, date], set[str]] = defaultdict(set)
    for row in rows:
        cols = [_text(h) for h in re.findall(r"<td\b[^>]*>(.*?)</td>", row, re.S | re.I)]
        if len(cols) != 12 or not re.fullmatch(r"[0-9]{4,6}", cols[0]):
            raise SourceError("法說會代號或明細不完整")
        sid, _, span, clock = cols[:4]
        dates = span.split("至")
        start, stop = parse_tw_date(dates[0]), parse_tw_date(dates[-1])
        if (len(dates) > 2 or not start or not stop or stop < start or start >= following or stop < month
                or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", clock)):
            raise SourceError("法說會日期或時間與查詢月份不符")
        if len(sid) != 4 or start < month or _UNAVAILABLE.search(" ".join((cols[4], cols[5], cols[10]))):
            continue
        slots[sid, start].add(clock if start == stop else f"{clock} 起至 {stop:%Y/%m/%d}")
    return [{"stock_id": sid, "date": first, "event_type": "法說會",
             "note": "公開資訊觀測站　" + "、".join(sorted(times))}
            for (sid, first), times in sorted(slots.items())]
