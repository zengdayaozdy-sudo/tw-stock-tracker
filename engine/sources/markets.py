"""大盤燈號輸入。保留各地交易日，補缺時不覆蓋已有的歷史。"""

from __future__ import annotations

import csv
import io
import json
from datetime import UTC, date, datetime, time, timedelta
from urllib.parse import quote
from zoneinfo import ZoneInfo

from engine.sources.common import SourceError, parse_tw_date, to_number
from engine.sources.official import market_points

SERIES = ("sox", "tsm_adr", "usd_twd", "foreign_tx_oi", "etf_0050")
US_SYMBOLS = {"sox": ("SOX", "index"), "tsm_adr": ("TSM", "stocks")}
NY = ZoneInfo("America/New_York")
# 0050 分割停牌公告 https://www.twse.com.tw/staticFiles/news/news/tsecnews/8a8216d696b406fc0196ce27c2e90063.pdf
SUSPENSIONS = {"etf_0050": [(date(2025, 6, 11), date(2025, 6, 17))]}


def parse_nasdaq(payload: dict, symbol: str) -> dict[date, float]:
    data = payload.get("data") or {}
    if data.get("symbol") != symbol:
        raise SourceError(f"Nasdaq 非指定代號 {symbol}")
    rows = (data.get("tradesTable") or {}).get("rows") or []
    if int(data.get("totalRecords", len(rows))) != len(rows):
        raise SourceError("Nasdaq 資料筆數不完整")
    prices = {}
    for row in rows:
        d = datetime.strptime(row["date"], "%m/%d/%Y").date()
        close = to_number(str(row.get("close", "")).removeprefix("$"))
        if close and close > 0:
            prices[d] = close
    return prices


def parse_yahoo(payload: dict, symbol: str) -> dict[date, float]:
    result = (payload.get("chart") or {}).get("result")
    if not result or result[0]["meta"]["symbol"] != symbol:
        raise SourceError(f"Yahoo Finance 非指定代號 {symbol}")
    data = result[0]
    prices = {}
    for ts, val in zip(data["timestamp"], data["indicators"]["quote"][0]["close"], strict=True):
        d = datetime.fromtimestamp(ts, NY).date()
        close = to_number(val)
        if close and close > 0:
            prices[d] = round(close, 2)
    return prices


def parse_bot(body: bytes, month: date) -> dict[date, float]:
    reader = csv.reader(io.StringIO(body.decode("utf-8-sig")))
    header = next(reader, [])
    spot = [i for i, name in enumerate(header) if name.strip() == "即期"]
    if len(spot) != 2 or header[:2] != ["資料日期", "幣別"]:
        raise SourceError(f"臺銀 {month:%Y-%m} 無即期買賣資料")
    prices = {}
    for row in reader:
        if len(row) <= spot[1] or row[1] != "USD":
            continue
        d = parse_tw_date(row[0])
        buy, sell = (to_number(row[i]) for i in spot)
        if d and d.replace(day=1) == month and buy and sell and 0 < buy <= sell:
            prices[d] = round((buy + sell) / 2, 6)
    return prices


def _verify_tx(values: dict[date, int], reference: dict) -> dict[date, int]:
    overlap = reference.keys() & values.keys()
    if not overlap or any(reference[d] != values[d] for d in overlap):
        raise SourceError("台指期備援檔缺少可核對的交易日，或外資淨未平倉與已知資料不符")
    return values


def parse_tx_archive(body: bytes, reference: dict) -> dict[date, int]:
    reader = csv.DictReader(io.StringIO(body.decode("utf-8-sig")), strict=True)
    values = {}
    for row in reader:
        d = parse_tw_date(row["日期"])
        net = to_number(row["外資台指期淨未平倉"])
        if not d or d in values or (net is not None and not net.is_integer()):
            raise SourceError("台指期 CSV 日期或口數異常")
        if net is not None:
            values[d] = int(net)
    return _verify_tx(values, reference)


def parse_tx_cycle(body: bytes, reference: dict, taiex: dict) -> dict[date, int]:
    """逐日陣列依序為外資、投信、自營商台指期淨未平倉及同日加權指數。"""
    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise SourceError("台指期 JSON 日期重複")
        return result

    try:
        raw = json.loads(body, object_pairs_hook=unique)
    except (ValueError, UnicodeError) as exc:
        raise SourceError("台指期 JSON 無法解析") from exc
    if not isinstance(raw, dict):
        raise SourceError("台指期 JSON 結構異常")
    values = {}
    for key, row in raw.items():
        d = parse_tw_date(key)
        if not d or d.isoformat() != key or not isinstance(row, list) or len(row) != 4:
            raise SourceError("台指期 JSON 日期或欄位異常")
        if d not in taiex or None in row:
            continue
        if not all(type(v) is int for v in row[:3]) or type(row[3]) not in (float, int) or row[3] != taiex[d]:
            raise SourceError(f"台指期 JSON 口數或同日加權指數不符 {d}")
        values[d] = row[0]
    return _verify_tx(values, reference)


def us_prices(exchange, series: str, start: date, end: date) -> dict:
    cfg, http = exchange.settings.sources["markets"], exchange.http
    symbol, kind = US_SYMBOLS[series]
    # 以美東已結束的日期為上限，不存今日盤中價格。台股訊號另嚴格限制為 D 以前的美股。
    end = min(end, datetime.now(NY).date() - timedelta(days=1))
    if end < start:
        return {}
    values = {}

    def add_valid(rows):
        for day, price in rows.items():
            if start <= day <= end and price and price > 0:
                values.setdefault(day, price)
        return bool(values) and (end - max(values)).days <= 4

    errors = []
    try:
        data = http.get_json(cfg["nasdaq"].format(symbol=symbol), {"assetclass": kind, "fromdate": start.isoformat(),
                            "todate": end.isoformat(), "limit": (end - start).days + 1})
        if add_valid(parse_nasdaq(data, symbol)):
            return values
    except (SourceError, KeyError, ValueError, TypeError, AttributeError, IndexError) as exc:
        errors.append(f"Nasdaq {exc}")
    ticker = "^SOX" if series == "sox" else symbol
    params = {"period1": int(datetime.combine(start, time.min, UTC).timestamp()),
              "period2": int(datetime.combine(end + timedelta(days=1), time.min, UTC).timestamp()), "interval": "1d"}
    try:
        data = http.get_json(cfg["yahoo_chart"].format(symbol=quote(ticker)), params)
        if add_valid(parse_yahoo(data, ticker)):
            return values
    except (SourceError, KeyError, ValueError, TypeError, AttributeError, IndexError) as exc:
        errors.append(f"Yahoo {exc}")
    if series == "sox":
        try:
            body = http.get_bytes(cfg["fred"], {"id": "NASDAQSOX", "cosd": start.isoformat(), "coed": end.isoformat()})
            add_valid({date.fromisoformat(r["observation_date"]): to_number(r["NASDAQSOX"])
                       for r in csv.DictReader(io.StringIO(body.decode("utf-8-sig")))})
        except (SourceError, KeyError, ValueError, TypeError, csv.Error) as exc:
            errors.append(f"FRED {exc}")
    if not values and errors:
        raise SourceError("、".join(errors))
    return values


def missing_points(repo, exchange, series: str, start: date, end: date, warnings: list[str]) -> list[dict]:
    """只補缺口，台股依加權指數交易日，美股依其自己的日曆。"""
    existing = dict(repo.series(series, start, end))
    values = {}
    if series in US_SYMBOLS:
        values = us_prices(exchange, series, start, end)
        last = max(existing.keys() | values.keys(), default=None)
        cutoff = min(end, datetime.now(NY).date() - timedelta(days=1))
        if last and (cutoff - last).days > 4:
            warnings.append(f"{series} 未取得近期收盤價，最新為 {last}")
        elif not last and (cutoff - start).days >= 7:
            warnings.append(f"{series} 查無美股收盤價")
    else:
        days = {d for d, _ in repo.series("taiex", start, end)} - existing.keys()
        for first, last in SUSPENSIONS.get(series, []):
            days = {d for d in days if not first <= d <= last}
        if not days:
            return []
        if series == "usd_twd":
            cfg = exchange.settings.sources["markets"]
            for month in sorted({d.replace(day=1) for d in days}):
                url = cfg["bot_usd"].format(month=month.strftime("%Y-%m"))
                try:
                    values.update(parse_bot(exchange.http.get_bytes(url), month))
                except (SourceError, UnicodeError, csv.Error) as exc:
                    warnings.append(str(exc))
        elif series == "foreign_tx_oi":
            try:
                values = {r["date"]: r["value"] for r in market_points(exchange, series, days)}
            except SourceError as exc:
                warnings.append(f"期交所最新資料讀取失敗 {exc}")
            if days - values.keys():
                check_start = start - timedelta(days=15)
                known = dict(repo.series(series, check_start, end)) | values
                cfg = exchange.settings.sources["markets"]
                try:
                    archive = parse_tx_archive(exchange.http.get_bytes(cfg["tx_archive"]), known)
                    values.update({d: v for d, v in archive.items() if d in days and d not in values})
                except (SourceError, KeyError, UnicodeError, csv.Error) as exc:
                    warnings.append(f"期貨 CSV 歷史資料無法核對 {exc}")
                if days - values.keys() and cfg.get("tx_cycle"):
                    try:
                        taiex = dict(repo.series("taiex", check_start, end))
                        cycle = parse_tx_cycle(exchange.http.get_bytes(cfg["tx_cycle"]), known | values, taiex)
                        values.update({d: v for d, v in cycle.items() if d in days and d not in values})
                    except SourceError as exc:
                        warnings.append(f"期貨 JSON 歷史資料無法核對 {exc}")
        elif series == "etf_0050":
            values = {r["date"]: r["value"] for r in market_points(exchange, series, days)}
        else:
            raise ValueError(series)
        missing = days - values.keys()
        if missing:
            warnings.append(f"{series} 有 {len(missing)} 個台股交易日未取得數值（含可能停牌日），最近 {max(missing)}")
    return [{"series": series, "date": d, "value": v} for d, v in sorted(values.items())
            if start <= d <= end and d not in existing]
