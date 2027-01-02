"""交易所日報 CSV 備援。只轉換已核對的表格，數值沿用日報的解析與驗證。"""

from __future__ import annotations

import csv
import io
import logging
import re
from datetime import date

from engine.sources.common import HttpClient, SourceError, parse_tw_date, to_number

log = logging.getLogger(__name__)
TWSE_KEYS = {"prices": "daily_all_site", "valuations": "valuation_site", "institutional": "institutional",
             "margin": "margin_site", "sbl": "sbl_site", "shareholding": "foreign_holding"}
TWSE_REPORTS = {endpoint: name for name, endpoint in TWSE_KEYS.items()}

TITLES = {
    "twse": {
        "prices": "每日收盤行情", "valuations": "個股日本益比、殖利率及股價淨值比",
        "institutional": "三大法人買賣超日報", "margin": "融資融券彙總", "sbl": "信用額度總量管制餘額表",
        "shareholding": "外資及陸資投資持股統計",
        "odd_lots": "盤中零股交易行情單",
    },
    "tpex": {
        "prices": "上櫃股票行情", "valuations": "上櫃股票個股本益比、殖利率、股價淨值比",
        "institutional": "三大法人日交易資訊", "margin": "融資融券餘額", "sbl": "信用額度總量管制餘額表",
        "shareholding": "櫃檯買賣股票僑外資及陸資持股比例排行表",
        "odd_lots": "盤中零股每日收盤行情",
    },
}
REQUIRED = {
    "twse": {
        "prices": ("證券代號", "證券名稱", "開盤價", "最高價", "最低價", "收盤價", "成交股數", "成交金額"),
        "odd_lots": ("證券代號", "當日第一次成交價", "當日最高價", "當日最低價", "當日最後一次成交價",
                     "成交股數", "成交筆數", "成交金額"),
        "margin": ("代號", "今日餘額"), "shareholding": ("證券代號", "全體外資及陸資持股比率"),
        "sbl": ("代號", "當日還券", "當日餘額"), "valuations": ("證券代號", "本益比", "股價淨值比", "殖利率(%)"),
    },
    "tpex": {
        "prices": ("代號", "名稱", "開盤", "最高", "最低", "收盤", "成交股數", "成交金額(元)"),
        "odd_lots": ("代號", "首筆成交價", "最高", "最低", "最後成交價", "成交股數", "成交筆數", "成交金額(元)"),
        "margin": ("代號", "資餘額", "券餘額"), "shareholding": ("代號", "僑外資及陸資持股比率(E=C/A)"),
        "sbl": ("股票代號", "融券當日餘額", "借券賣出當日還券", "借券賣出當日餘額"),
        "valuations": ("股票代號", "本益比", "股價淨值比", "殖利率(%)"),
    },
}


def _header(rows, market, key, day):
    title = TITLES[market][key]
    if market == "twse" or key == "institutional":
        # 上市行情及融資券前面還有其他表格，檢查目標表格自己的標題日期。
        matches = [i for i, row in enumerate(rows) if row and title in row[0]]
        if len(matches) != 1:
            raise SourceError(f"CSV 找不到唯一的{title}")
        pos = matches[0]
        stamp = rows[pos][0].strip().split()[0]
        if key == "prices":
            if pos + 1 >= len(rows) or rows[pos + 1][:1] != ["(元,股)"]:
                raise SourceError("上市行情 CSV 單位不符")
            pos += 1
        if key in ("margin", "sbl"):
            group = rows[pos + 1] if pos + 1 < len(rows) else []
            if group[2:3] != ["融資" if key == "margin" else "融券"] or group[8:9] != [
                "融券" if key == "margin" else "借券賣出"
            ]:
                raise SourceError(f"CSV {title} 分組異動")
            pos += 1
    else:
        if len(rows) < 3 or not rows[0] or not rows[1] or not rows[0][0].startswith(title):
            raise SourceError(f"CSV 缺少{title}")
        stamp = rows[1][0].strip().removeprefix("資料日期:")
        pos = 2 if key == "valuations" else 1
    if parse_tw_date(stamp) != day or pos + 1 >= len(rows):
        raise SourceError(f"CSV {title} 日期不符或缺少欄名")
    fields = [x.strip() for x in rows[pos + 1]]
    while fields and not fields[-1]:
        fields.pop()
    if key == "institutional":
        _institutional_fields(fields, market)
        code = 0
    else:
        required = REQUIRED[market][key]
        if not all(k in fields for k in required):
            raise SourceError(f"CSV {title} 欄位異動")
        code = fields.index(required[0])
        if market == "tpex" and key == "sbl":
            fields = [x.removeprefix("融券").removeprefix("借券賣出") for x in fields]
    return pos + 2, fields, code


def _institutional_fields(fields, market):
    if market == "tpex":
        groups = ["外資及陸資(不含外資自營商)", "外資自營商", "外資及陸資", "投信",
                  "自營商(自行買賣)", "自營商(避險)", "自營商"]
        expected = [f"{g}-{k}股數" for g in groups for k in ("買進", "賣出", "買賣超")]
        if fields != ["代號", "名稱", *expected, "三大法人買賣超股數合計"]:
            raise SourceError("上櫃三大法人 CSV 分類或順序異動")
        fields[2:-1] = [x.split("-")[-1] for x in expected]
    else:
        if (len(fields) != 19 or fields[:2] != ["證券代號", "證券名稱"]
                or fields[4] != "外陸資買賣超股數(不含外資自營商)" or fields[10:12] != ["投信買賣超股數", "自營商買賣超股數"]
                or fields[-1] != "三大法人買賣超股數"):
            raise SourceError("上市三大法人 CSV 分類或順序異動")


def _check_institutional(row, market):
    values = [to_number(v) for v in row[2:]]
    if any(v is None or not v.is_integer() for v in values):
        raise SourceError("三大法人 CSV 股數異常")
    offsets = range(0, 21, 3) if market == "tpex" else (0, 3, 6, 10, 13)
    if any(values[i] - values[i + 1] != values[i + 2] for i in offsets):
        raise SourceError("三大法人 CSV 買賣差額異常")
    # 外資自營商不重複算入外資。
    components = (2, 11, 20) if market == "tpex" else (2, 8, 9)
    if sum(values[i] for i in components) != values[-1]:
        raise SourceError("三大法人 CSV 合計異常")


def _check_prices(row, fields, market):
    keys = REQUIRED[market]["prices"][2:]
    op, hi, lo, close, volume, amount = (to_number(row[fields.index(k)]) for k in keys)
    if all(row[fields.index(k)].strip() in ("--", "---") for k in keys[:4]):
        return  # 成交股數可含零股，官方未列一般交易收盤價時不自行估價。
    if (not all(v is not None and v > 0 for v in (op, hi, lo, close, volume, amount))
            or not lo <= min(op, close) <= max(op, close) <= hi or not volume.is_integer()):
        raise SourceError("成交行情 CSV 價量異常")


def daily_csv(body: bytes, market: str, key: str, day: date) -> dict:
    try:
        text = body.decode("utf-8-sig") if body.startswith(b"\xef\xbb\xbf") else body.decode("cp950")
        if (market, key) == ("twse", "prices"):
            # 前段指數表的說明文字有未跳脫的引號。從收盤行情標題起嚴格讀取，日期仍逐次核對。
            start = re.search(r'(?m)^"\d+年\d+月\d+日\s+每日收盤行情', text)
            if not start:
                raise SourceError("CSV 缺少每日收盤行情標題")
            text = text[start.start():]
        rows = list(csv.reader(io.StringIO(text, newline=""), strict=True))
    except (UnicodeError, csv.Error) as exc:
        raise SourceError("交易所日報 CSV 解碼失敗") from exc
    start, fields, code = _header(rows, market, key, day)
    data, seen = [], set()
    for raw in rows[start:]:
        if market == "tpex" and key == "prices" and raw and raw[0] == "管理股票":
            break  # JSON 取第一張一般交易表，管理股票另表列出。
        if len(raw) <= code or not re.fullmatch(r"[1-9][0-9]{3}", raw[code].strip()):
            continue
        sid = raw[code].strip()
        if sid in seen or len(raw) < len(fields) or any(raw[len(fields):]):
            raise SourceError(f"{market} {key} CSV 代號重複或欄位數異常")
        seen.add(sid)
        row = raw[:len(fields)]
        if key == "institutional":
            _check_institutional(row, market)
        elif key == "prices":
            _check_prices(row, fields, market)
        data.append(row)
    if len(data) < 200:
        raise SourceError(f"{market} {key} CSV 普通股資料不足")
    table = {"title": TITLES[market][key], "fields": fields, "data": data}
    if market == "twse" and key in ("prices", "margin"):
        return {"date": day.strftime("%Y%m%d"), "stat": "OK", "tables": [table]}
    return {"date": day.strftime("%Y%m%d"), "stat": "OK", **table}


def request_daily(http: HttpClient, url: str, market: str, key: str, day: date, params: dict | None = None) -> dict:
    """同個查詢只換回應格式。來源沒有發布、限流或拒絕存取時不再嘗試。"""
    try:
        payload = http.get_json(url, params) if params else http.get_json(url)
        if not isinstance(payload, dict):
            raise SourceError("日報回應格式異常")
        if str(payload.get("stat", "OK")).lower() != "ok":
            return payload
        if parse_tw_date(payload.get("date")) != day:
            raise SourceError("日報日期不符")
        tables = payload.get("tables") or [payload]
        check_title = key == "odd_lots" or (market == "twse" and key in ("prices", "margin"))
        title = TITLES[market][key] if check_title else ""
        if not any(isinstance(t, dict) and title in str(t.get("title")) and t.get("data") and t.get("fields")
                   for t in tables):
            raise SourceError("日報缺少表格")
        return payload
    except SourceError as exc:
        if re.search(r"\b(?:401|403|429)\b|驗證碼|拒絕|太過頻繁", str(exc)):
            raise
        try:
            if params:
                body = http.get_bytes(url, {**params, "response": "csv"})
            elif "response=json" in url:
                body = http.get_bytes(url.replace("response=json", "response=csv"))
            else:
                raise SourceError("日報未設定回應格式") from exc
            result = daily_csv(body, market, key, day)
        except SourceError as backup:
            raise SourceError(f"{market} {day} {key} JSON 與 CSV 均無法使用：{exc}、{backup}") from backup
        log.info("%s %s %s 使用同日 CSV 備援", market, day, key)
        return result
