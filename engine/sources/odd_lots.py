"""盤中零股行情。金額為元，成交量為股。沒有成交時保留零量，價格留空。"""

from __future__ import annotations

from datetime import date

from engine.sources.archive import _daily_table
from engine.sources.common import SourceError, to_number
from engine.sources.daily_csv import REQUIRED, TITLES, request_daily
from engine.sources.exchanges import _is_common_stock

_KEY = "odd_lots"


def parse_odd_lots(payload: dict, market: str, day: date) -> list[dict]:
    table = _daily_table(payload, _KEY, market, day)
    names = REQUIRED[market][_KEY]
    fields = [str(s).strip() for s in table["fields"]]
    if TITLES[market][_KEY] not in str(table.get("title")) or any(fields.count(s) != 1 for s in names):
        raise SourceError(f"{market} {day} 盤中零股報表或欄位不符")
    cols = [fields.index(name) for name in names]
    rows = []
    seen = set()
    for raw in table["data"]:
        if not isinstance(raw, list) or len(raw) <= cols[0]:
            raise SourceError(f"{market} {day} 盤中零股缺少代號")
        sid = str(raw[cols[0]]).strip()
        if not _is_common_stock(sid):
            continue
        if sid in seen or len(raw) != len(fields):
            raise SourceError(f"{sid} {day} 零股代號重複或資料長度異常")
        seen.add(sid)
        numbers = [to_number(raw[i]) for i in cols[1:]]
        if any(n is None or n < 0 or not n.is_integer() for n in numbers[4:]):
            raise SourceError(f"{sid} {day} 零股成交量、筆數或金額異常")
        volume, count, turnover = map(int, numbers[4:])
        op, high, low, close = numbers[:4]
        if volume == 0:
            # 上市無成交以橫線呈現，上櫃則為 0.00。未知文字不能視為無成交。
            if count or turnover or any(
                value != 0 and str(raw[i]).strip() not in ("", "-", "--", "---")
                for i, value in zip(cols[1:5], numbers[:4], strict=True)
            ):
                raise SourceError(f"{sid} {day} 零股零量與價格或成交金額不符")
            op = high = low = close = None
        elif (any(n is None or n <= 0 for n in numbers[:4])
              or not (low <= op <= high and low <= close <= high)
              or not count <= volume <= count * 999
              # 成交金額以元呈現，每筆預留不到一元的尾差。
              or not low * volume - count <= turnover <= high * volume + count):
            raise SourceError(f"{sid} {day} 盤中零股價量不符")
        rows.append({"stock_id": sid, "date": day, "open": op, "high": high, "low": low, "close": close,
                     "volume": volume, "trades": count, "turnover": turnover})
    if not rows:
        raise SourceError(f"{market} {day} 無普通股零股資料")
    return rows


def daily_odd_lots(exchange, market: str, day: date) -> list[dict]:
    url = exchange.settings.sources["archive"][_KEY][market]
    params = {"date": day.strftime("%Y%m%d" if market == "twse" else "%Y/%m/%d"), "response": "json"}
    payload = request_daily(exchange.http, url, market, _KEY, day, params)
    rows = parse_odd_lots(payload, market, day)
    if len(rows) < 200 or not any(r["volume"] for r in rows):
        raise SourceError(f"{market} {day} 盤中零股資料量不足")
    return rows
