"""免金鑰的台灣官方資料。只採用可核對期別、日期及單位的資料。"""

from __future__ import annotations

from datetime import date, timedelta
from math import isfinite

from engine.sources.common import SourceError, parse_tw_date, to_int, to_number
from engine.sources.exchanges import _is_common_stock, _rows, _table
from engine.sources.finmind import revenue_published_date


def monthly_revenue(exchange, as_of: date, expected: str) -> dict[str, dict]:
    rows = {}
    for r in exchange.month_revenue():
        raw = r["period"].replace("/", "").replace("-", "")
        if len(raw) not in (5, 6) or not raw.isdigit():
            continue
        y, m = int(raw[:-2]) + (1911 if len(raw) == 5 else 0), int(raw[-2:])
        if f"{y:04d}-{m:02d}" != expected:
            continue
        issued, amount = r["issued"], r["revenue"]
        if not issued or issued > as_of or amount is None or not isfinite(amount):
            continue
        sid = r["stock_id"]
        rows[sid] = {"stock_id": sid, "period_type": "month", "period": expected,
                     "published_date": max(issued, revenue_published_date(y, m)),
                     "metrics": {"revenue": round(amount * 1000)}}  # 公開資訊觀測站以仟元計
    return rows


def foreign_holdings(exchange, market: str, day: date) -> list[dict]:
    payload = exchange.raw(market, "foreign_holding", date=day.strftime("%Y%m%d"))
    if market == "twse":
        if payload.get("stat") != "OK" or parse_tw_date(payload.get("date")) != day:
            return []
        data = _table(payload)
        code, ratio = "證券代號", "全體外資及陸資持股比率"
    else:
        data = [r for r in _rows(payload) if parse_tw_date(r.get("Date")) == day]
        code, ratio = "SecuritiesCompanyCode", "PercentageOfSharesOC/FMIHeld"
    out = []
    for r in data:
        sid = str(r.get(code, "")).strip()
        pct = to_number(str(r.get(ratio, "")).strip().removesuffix("%"))
        if _is_common_stock(sid) and pct is not None and 0 <= pct <= 100:
            out.append({"stock_id": sid, "date": day, "foreign_holding_pct": pct})
    return out


def market_points(exchange, series: str, days: set[date]) -> list[dict]:
    """依缺少的台股交易日取值。一次只抓近期缺口，大量歷史另由回補流程處理。"""
    values = {}
    if series == "foreign_tx_oi":
        data = _rows(exchange.raw("taifex", "open_interest"))
        for r in data:
            if r.get("ContractCode") != "臺股期貨" or r.get("Item") != "外資及陸資":
                continue
            d = parse_tw_date(r.get("Date"))
            net = to_int(r.get("OpenInterest(Net)"))
            long, short = to_int(r.get("OpenInterest(Long)")), to_int(r.get("OpenInterest(Short)"))
            if d in days and None not in (net, long, short) and net == long - short:
                values[d] = net
    elif series == "etf_0050":
        for month in sorted({d.replace(day=1) for d in days}):
            payload = exchange.raw("twse", series, date=month.strftime("%Y%m%d"))
            if payload.get("stat") != "OK" or "0050" not in payload.get("title", "").split():
                continue
            for r in _table(payload):
                d = parse_tw_date(r.get("日期"))
                close = to_number(r.get("收盤價"))
                if d in days and close and isfinite(close) and close > 0:
                    values[d] = close
    return [{"series": series, "date": d, "value": v} for d, v in sorted(values.items())]


def recent_points(repo, exchange, series: str, start: date, end: date) -> list[dict] | None:
    """None 代表要改查歷史來源。只在日曆完整且近期缺口可全補齊時跳過歷史來源。"""
    if series not in ("etf_0050", "foreign_tx_oi") or start < end - timedelta(days=31):
        return None
    dates = {d for d, _ in repo.series("taiex", start, end)}
    if end not in dates:
        return None
    missing = dates - {d for d, _ in repo.series(series, start, end)}
    if not missing:
        return []
    try:
        rows = market_points(exchange, series, missing)
    except (SourceError, ValueError, KeyError, AttributeError, TypeError):
        return None
    return rows if {r["date"] for r in rows} == missing else None
