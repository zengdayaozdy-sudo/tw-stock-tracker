"""證交所、櫃買中心按交易日查詢的免費整批報表。"""

from __future__ import annotations

import logging
from datetime import date, timedelta

from engine.sources.common import SourceError, parse_tw_date, pick, to_int, to_number
from engine.sources.exchanges import _col, _is_common_stock, _sbl_balance, _table

TWSE_KEYS = {"prices": "daily_all_site", "valuations": "valuation_site", "institutional": "institutional",
             "margin": "margin_site", "sbl": "sbl_site", "shareholding": "foreign_holding"}
log = logging.getLogger(__name__)


def _daily_table(payload, key: str, market: str, day: date) -> dict:
    if not isinstance(payload, dict) or str(payload.get("stat")).lower() != "ok":
        raise SourceError(f"{market} {day} {key} 無有效報表")
    if parse_tw_date(payload.get("date")) != day:
        raise SourceError(f"{market} {key} 交易日不符 {day}")
    tables = payload.get("tables") or [payload]
    title = {"prices": "每日收盤行情", "margin": "融資融券彙總"}.get(key) if market == "twse" else None
    for table in tables:
        if title and title not in str(table.get("title")):
            continue
        if table.get("fields") and table.get("data"):
            return table
    raise SourceError(f"{market} {day} {key} 無資料列")


def _numbers(key, market, fields, raw, r):
    if key == "prices":
        return {"open": to_number(pick(r, "開盤價", "開盤")), "high": to_number(pick(r, "最高價", "最高")),
                "low": to_number(pick(r, "最低價", "最低")), "close": to_number(pick(r, "收盤價", "收盤")),
                "volume": to_int(r.get("成交股數")), "turnover": to_int(pick(r, "成交金額", "成交金額(元)"))}
    if key == "valuations":
        return {"pe": to_number(r.get("本益比")), "pb": to_number(r.get("股價淨值比")),
                "dividend_yield": to_number(r.get("殖利率(%)"))}
    if key == "institutional":
        if market == "tpex":
            # 依序為外陸資（不含外資自營商）、外資自營商、外資合計、投信、自營、避險、自營商合計。
            cols = [i for i, f in enumerate(fields) if f == "買賣超股數"]
            if len(cols) != 7:
                raise SourceError("上櫃三大法人欄位異動")
            return {"foreign_net": to_int(raw[cols[0]]), "trust_net": to_int(raw[cols[3]]),
                    "dealer_net": to_int(raw[cols[6]])}
        return {"foreign_net": to_int(_col(r, "外陸資買賣超股數")), "trust_net": to_int(_col(r, "投信買賣超股數")),
                "dealer_net": to_int(_col(r, "自營商買賣超股數", exclude=("外資", "自行", "避險")))}
    if key == "margin":
        if market == "twse":
            cols = [i for i, f in enumerate(fields) if f == "今日餘額"]
            if len(cols) != 2:
                raise SourceError("上市融資融券欄位異動")
            return {"margin_balance": to_int(raw[cols[0]]), "short_balance": to_int(raw[cols[1]])}
        return {"margin_balance": to_int(r.get("資餘額")), "short_balance": to_int(r.get("券餘額"))}
    if key == "sbl":
        return {"sbl_balance": _sbl_balance(fields, raw, market)}
    if key == "shareholding":
        pct = to_number(str(pick(r, "全體外資及陸資持股比率", "僑外資及陸資持股比率(E=C/A)")).strip().removesuffix("%"))
        return {"foreign_holding_pct": pct if pct is not None and 0 <= pct <= 100 else None}
    raise ValueError(key)


def parse_daily(payload, market: str, key: str, day: date) -> list[dict]:
    table = _daily_table(payload, key, market, day)
    fields = [s.strip() for s in table["fields"]]
    rows = []
    rejected = 0
    for raw in table["data"]:
        if len(raw) < len(fields):
            continue
        r = dict(zip(fields, raw, strict=False))
        sid = str(pick(r, "證券代號", "股票代號", "代號") or "").strip()
        if not _is_common_stock(sid):
            continue
        values = _numbers(key, market, fields, raw, r)
        if key == "prices" and (not values["close"] or values["close"] <= 0):
            continue
        if any(v is not None for v in values.values()):
            if key == "prices" and market == "tpex" and r.get("名稱"):
                values["name"] = str(r["名稱"]).strip()
            rows.append({"stock_id": sid, "date": day, **values})
        elif key == "sbl":
            rejected += 1
    if rejected:
        log.warning("%s %s 借券日報有 %d 筆餘額無法核對，已略過", market, day, rejected)
        if rejected > max(3, len(rows) // 100):
            raise SourceError(f"{market} {day} 借券日報大量餘額異常")
    if not rows:
        raise SourceError(f"{market} {day} {key} 找不到有效的普通股資料")
    return rows


def daily_archive(exchange, market: str, key: str, day: date) -> list[dict]:
    if market == "twse":
        payload = exchange.raw(market, TWSE_KEYS[key], date=day.strftime("%Y%m%d"))
    else:
        params = {"date": day.strftime("%Y/%m/%d"), "response": "json"}
        if key == "institutional":
            params["type"] = "Daily"
        url = exchange.settings.sources["archive"][market][key]
        payload = exchange.http.get_json(url, params)
    return parse_daily(payload, market, key, day)


def parse_actions(payload, kind: str, start: date, end: date, ids: set[str]) -> list[dict]:
    status = str(payload.get("stat", ""))
    if "沒有符合條件的資料" in status:
        return []
    if status.lower() != "ok":
        raise SourceError(f"{kind} 查詢失敗 {status[:100]}")
    tables = payload.get("tables") or [payload]
    rows = {}
    for table in tables:
        fields = table.get("fields") or []
        expected = ({"除權息日期", "資料日期", "恢復買賣日期"}, {"股票代號", "ETF代號", "代號", "證券代號"},
                    {"除權息前收盤價", "停止買賣前收盤價格", "最後交易日之收盤價格"},
                    {"除權息參考價", "恢復買賣參考價", "減資恢復買賣開始日參考價格", "恢復買賣開始參考價"})
        if not all(names.intersection(fields) for names in expected):
            raise SourceError(f"{kind} 參考價欄位異動")
        for r in _table(table):
            sid = str(pick(r, "股票代號", "ETF代號", "代號", "證券代號") or "").strip()
            if sid not in ids:
                continue
            day = parse_tw_date(pick(r, "資料日期", "除權息日期", "恢復買賣日期"))
            before = to_number(pick(r, "除權息前收盤價", "停止買賣前收盤價格", "最後交易日之收盤價格"))
            after = to_number(pick(r, "除權息參考價", "恢復買賣參考價", "減資恢復買賣開始日參考價格", "恢復買賣開始參考價"))
            if not after:
                after = to_number(pick(r, "開盤競價基準", "開始交易基準價"))
            if day is None or not start <= day <= end or not before or not after or min(before, after) <= 0:
                continue
            if abs(after / before - 1) <= 1e-6:
                continue
            rows[sid, day] = {"stock_id": sid, "date": day, "kind": "split" if kind == "etf_split" else kind,
                              "before_price": before, "after_price": after}
    return list(rows.values())


def action_ranges(market: str, kind: str, start: date, end: date):
    """證交所除息明細量大，分季下載，其他表每次最多一年。"""
    days = 90 if market == "twse" and kind == "dividend" else 365
    while end >= start:
        first = max(start, end - timedelta(days=days - 1))
        yield first, end
        end = first - timedelta(days=1)


def actions(exchange, market: str, kind: str, start: date, end: date, ids: set[str]) -> list[dict]:
    fmt = "%Y%m%d" if market == "twse" else "%Y/%m/%d"
    url = exchange.settings.sources["archive"]["actions"][market][kind]
    payload = exchange.http.get_json(url, {"startDate": start.strftime(fmt), "endDate": end.strftime(fmt),
                                           "response": "json"})
    return parse_actions(payload, kind, start, end, ids)
