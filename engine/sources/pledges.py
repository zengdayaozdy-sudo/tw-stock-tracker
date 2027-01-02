"""公開資訊觀測站 IRB180 董監質押月報，上市、上櫃分別出表。"""

from __future__ import annotations

import re
from datetime import date
from html import unescape

from engine.sources.common import SourceError

MARKETS = {"twse": "sii", "tpex": "otc"}


def parse_pledge_month(raw: bytes, market: str, month: date) -> tuple[dict[str, float], date]:
    """嚴格核對表名、交易所、資料年月、出表日、欄位與成數級距，包括明列的 0.00。"""
    try:
        doc = raw.decode("cp950")
    except UnicodeDecodeError as exc:
        raise SourceError("IRB180 月報編碼錯誤") from exc
    codes = re.findall(r"""\bname=["']?Market["']?\s+value=["']([^"']+)["']""", doc, re.I)
    if market not in MARKETS or codes != [MARKETS[market]]:
        raise SourceError(f"IRB180 月報市場與 {market} 不符")
    # 標題、資料月份在第一個表格之前。只讀文字，不執行網頁中的程式。
    doc = re.sub(r"<script\b[^>]*>.*?</script\s*>", "", doc, flags=re.I | re.S)
    head = re.split(r"<table\b", doc, maxsplit=1, flags=re.I)[0]
    head = "".join(unescape(re.sub(r"<[^>]+>", "", head)).split()).replace("：", ":")
    if ("[IRB180]董事、監察人質權設定" not in head or "佔董事及監察人實際持有股數彙總表" not in head
            or re.findall(r"資料年月:(\d+)", head) != [f"{month.year-1911}{month.month:02d}"]):
        raise SourceError(f"IRB180 月報表名或資料年月與 {month:%Y-%m} 不符")
    stamps = re.findall(r"日期:(\d{3})/(\d{1,2})/(\d{1,2})(?!\d)", head)
    if len(stamps) != 1:
        raise SourceError("IRB180 月報缺少單一出表日")
    try:
        y, m, d = map(int, stamps[0])
        issued = date(y + 1911, m, d)
    except ValueError as exc:
        raise SourceError("IRB180 出表日不正確") from exc
    if issued.replace(day=1) <= month.replace(day=1):
        raise SourceError("IRB180 出表日早於資料月份結束")

    cells = re.findall(r"<td\b[^>]*>(.*?)</td\s*>", doc, re.I | re.S)
    if (len(cells) != len(re.findall(r"<td\b", doc, re.I)) or not re.search(r"</html\s*>", doc, re.I)
            or ["".join(c.split()) for c in cells[:2]] != ["百分比", "公司名稱"]):
        raise SourceError("IRB180 月報欄位錯誤或內容不完整")
    result = {}
    band = None
    for raw_cell in cells[2:]:
        cell = " ".join(unescape(raw_cell).split())
        if not cell:
            continue
        if label := re.fullmatch(r"([2-9]0)\s*以(上|下)", cell):
            level = int(label[1]) if label[2] == "上" else 0
            if (not level and label[1] != "20") or (band is not None and level >= band):
                raise SourceError("IRB180 百分比級距順序錯誤")
            band = level
            continue
        row = re.fullmatch(r"([1-9][0-9]{3}) [^<>]+ (\d{1,3}\.\d{2})", cell)
        if row is None or band is None:
            raise SourceError("IRB180 月報公司欄格式異常")
        sid, ratio = row[1], float(row[2])
        # 級距由原始比值決定，表列數值則四捨五入到小數點後兩位。
        if sid in result or not band <= ratio <= (band + 10 if band else 20):
            raise SourceError(f"IRB180 {sid} 代號重複或質押比不在級距內")
        result[sid] = ratio
    if band != 0 or not result:
        raise SourceError("IRB180 月報缺少末段資料")
    return result, issued


def pledge_month(exchange, market: str, month: date) -> tuple[dict[str, float], date]:
    url = exchange.settings.sources["mops"]["pledge_month"].format(
        market=MARKETS[market], year=month.year - 1911, month=month.month)
    ratios, issued = parse_pledge_month(exchange.http.get_bytes(url), market, month)
    if len(ratios) < 300:
        raise SourceError(f"{market} IRB180 月報公司數不足")
    return ratios, issued
