"""證交所（上市）與櫃買中心（上櫃）免費公開資料。

全市場一次抓取。官方欄位偶有改名，
解析時用 `pick` 依序嘗試多個名稱；欄位須以 `engine.cli probe` 在 GitHub Actions 實測確認。
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field
from datetime import date, datetime, time
from functools import lru_cache
from typing import Any

import yaml

from engine.config import CONFIG_DIR, TZ, Settings
from engine.sources.common import HttpClient, SourceError, parse_tw_date, pick, to_int, to_number
from engine.sources.daily_csv import TWSE_REPORTS, request_daily
from engine.sources.restrictions import Notice, fetch_restrictions


def _rows(payload: Any) -> list[dict]:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("data", "aaData", "tables"):
            if isinstance(payload.get(key), list):
                return payload[key]
    raise SourceError(f"無法解析回傳內容：{str(payload)[:200]}")


def _table(payload: dict) -> list[dict]:
    """把 {fields: [...], data: [[...]]} 轉成 dict 列表。"""
    fields = payload.get("fields") or []
    return [dict(zip(fields, row, strict=False)) for row in payload.get("data") or []]


def _col(row: dict, *keywords: str, exclude: tuple[str, ...] = ()) -> Any:
    """以關鍵字比對欄位名稱。完全相符優先，其次為包含全部關鍵字且不含排除字的欄位。"""
    if len(keywords) == 1 and keywords[0] in row:
        return row[keywords[0]]
    for name, value in row.items():
        key = name.strip().lower()
        if all(k.lower() in key for k in keywords) and not any(x.lower() in key for x in exclude):
            return value
    return None


def industry_name(code: Any) -> str | None:
    """證交所／櫃買產業代碼轉名稱（對照表在 config/industries.yaml），查無則保留代碼。"""
    if code in (None, ""):
        return None
    code = str(code).strip().zfill(2)
    return _industries().get(code, code)


@lru_cache(maxsize=1)
def _industries() -> dict[str, str]:
    with (CONFIG_DIR / "industries.yaml").open(encoding="utf-8") as f:
        return {str(k).zfill(2): v for k, v in (yaml.safe_load(f) or {}).items()}


def shares_outstanding(capital: Any, par: Any) -> int | None:
    """實收資本額 ÷ 每股面額 = 發行股數（面額字串如「新台幣 10.0000元」）。"""
    cap = to_number(capital)
    m = re.search(r"[\d.]+", str(par or ""))
    face = float(m.group()) if m else 10.0
    if not cap or face <= 0:
        return None
    return round(cap / face)


def _is_common_stock(code: str | None) -> bool:
    """只保留 4 碼普通股，排除 ETF、權證、特別股等。"""
    return bool(code) and len(code) == 4 and code.isdigit() and not code.startswith("0")


def _sbl_balance(fields: list[str], raw: list, market: str) -> int | None:
    # 上櫃先列融券再列借券，兩欄同名。借券在「當日還券」之後，單位為股。
    cols = [i for i, f in enumerate(fields) if f == "當日餘額"]
    if len(cols) != (2 if market == "tpex" else 1) or "當日還券" not in fields[:cols[-1]]:
        raise SourceError("借券賣出餘額欄位異動")
    balance = to_int(raw[cols[-1]])
    # 直接核對日報內的股數等式，避免同名欄位調換而誤取融券餘額。
    end = cols[-1]
    if end >= 4 and fields[end-4:end-1] == ["前日餘額", "當日賣出", "當日還券"]:
        previous, sold, returned, delta = (to_int(x) for x in raw[end-4:end])
        if None not in (previous, sold, returned, delta, balance) and previous + sold - returned + delta != balance:
            # 例如終止上市的股票餘額歸零。略過該股票，其他列仍可驗證。
            return None
    if balance is not None and balance < 0:
        raise SourceError("借券賣出餘額不可為負")
    return balance


def _institutional_amount_rows(payload: dict, day: date) -> list[dict]:
    """證交所 BFI82U 的外資自營商已計入自營商，計算三類總額時只取一次。"""
    if not isinstance(payload, dict) or parse_tw_date(payload.get("date")) != day:
        raise SourceError("證交所法人金額日期不符")
    rows = {}
    for r in _table(payload):
        name = str(_col(r, "單位名稱") or "").strip().replace("（", "(").replace("）", ")")
        buy, sell, net = (to_number(_col(r, field)) for field in ("買進金額", "賣出金額", "買賣差額"))
        if not name or name in rows or None in (buy, sell, net) or buy - sell != net:
            raise SourceError("證交所法人金額有重複、缺值或買賣差額不符")
        rows[name] = (buy, sell, net)
    foreign = "外資及陸資(不含外資自營商)"
    dealer, hedge = "自營商(自行買賣)", "自營商(避險)"
    parts = (foreign, "投信", dealer, hedge)
    if not all(k in rows for k in (*parts, "合計")):
        raise SourceError("證交所法人金額缺少分類或合計")
    if any(sum(rows[k][i] for k in parts) != rows["合計"][i] for i in range(3)):
        raise SourceError("證交所法人金額與合計不符")
    return [
        {"series": "inst_foreign", "date": day, "value": rows[foreign][2]},
        {"series": "inst_trust", "date": day, "value": rows["投信"][2]},
        {"series": "inst_dealer", "date": day, "value": rows[dealer][2] + rows[hedge][2]},
    ]


def _institutional_amount_csv(raw: bytes, day: date) -> list[dict]:
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp950")
    reader = csv.reader(io.StringIO(text))
    title = next(reader, [])
    match = re.match(r"^(\d{3,4}年\d{1,2}月\d{1,2}日)\s*三大法人買賣金額統計表", title[0].strip() if title else "")
    if not match or parse_tw_date(match[1]) != day:
        raise SourceError("證交所法人金額 CSV 日期或標題不符")
    fields = next(reader, [])
    rows = []
    for row in reader:
        if not row or not row[0].strip():
            continue
        rows.append(row)
        if row[0].strip() == "合計":
            break
    return _institutional_amount_rows({"date": day, "fields": fields, "data": rows}, day)


@dataclass
class ExchangeClient:
    settings: Settings
    http: HttpClient
    _openapi_date: date | None = field(default=None, init=False, repr=False)
    last_errors: list[str] = field(default_factory=list)
    confirmed_status: set[tuple[str, str]] = field(default_factory=set, init=False)

    def _url(self, market: str, key: str, **fmt: str) -> str:
        url = self.settings.sources[market]["endpoints"][key]
        return url.format(**fmt) if fmt else url

    def raw(self, market: str, key: str, **fmt: str) -> Any:
        url = self._url(market, key, **fmt)
        if market == "twse" and key in TWSE_REPORTS and (day := parse_tw_date(fmt.get("date"))):
            return request_daily(self.http, url, market, TWSE_REPORTS[key], day)
        return self.http.get_json(url)

    def _twse_site(self, key: str, trade_date: date, table_title: str | None = None) -> list[dict] | None:
        """證交所網站版（當天更新）。查無當日資料或格式不符時回傳 None，由呼叫端改用 OpenAPI。"""
        if key not in self.settings.sources["twse"]["endpoints"]:
            return None
        try:
            payload = self.raw("twse", key, date=trade_date.strftime("%Y%m%d"))
        except SourceError:
            return None
        if not isinstance(payload, dict) or payload.get("stat") not in (None, "OK"):
            return None
        if parse_tw_date(payload.get("date")) != trade_date:
            return None
        if table_title:
            for t in payload.get("tables") or []:
                if table_title in (t.get("title") or "") and t.get("data"):
                    return [dict(zip(t.get("fields") or [], row, strict=False)) for row in t["data"]]
            return None
        return _table(payload) or None

    def openapi_date(self) -> date | None:
        """證交所 OpenAPI 目前資料的交易日（OpenAPI 各資料集同步更新，融資券沒有日期欄位，以此為準）。"""
        if self._openapi_date is None:
            dates = [parse_tw_date(pick(r, "Date")) for r in _rows(self.raw("twse", "daily_all"))]
            self._openapi_date = max((d for d in dates if d), default=None)
        return self._openapi_date

    def _tpex_daily(self, key: str, day: date) -> tuple[list[dict], list[dict]]:
        """分開回傳待解析的 OpenAPI 列與已正規化的指定日期日報，兩者只會使用一份。"""
        from engine.sources.archive import daily_archive

        endpoint = {"prices": "daily_all", "valuations": "valuation_all", "institutional": "institutional",
                    "margin": "margin_all", "sbl": "sbl"}[key]
        error = None
        try:
            rows = _rows(self.raw("tpex", endpoint))
            if not all(isinstance(r, dict) for r in rows):
                raise SourceError(f"上櫃 {key} OpenAPI 欄位異動")
        except SourceError as exc:
            if any(code in str(exc) for code in ("HTTP 429", "429 Too Many Requests", "403 Forbidden")):
                raise
            rows, error = [], exc
        current = [r for r in rows if parse_tw_date(pick(r, "Date", "資料日期")) == day]
        if any(_is_common_stock(pick(r, "SecuritiesCompanyCode", "Code", "代號")) for r in current):
            return current, []
        try:
            report = daily_archive(self, "tpex", key, day)
            if len({r["stock_id"] for r in report}) != len(report):
                raise SourceError(f"上櫃 {key} 日報代號重複")
            if key == "prices":
                for r in report:
                    if (not r.get("name") or not all((r.get(k) or 0) > 0 for k in
                            ("open", "high", "low", "close", "volume", "turnover"))
                            or not r["low"] <= min(r["open"], r["close"]) <= max(r["open"], r["close"]) <= r["high"]):
                        raise SourceError(f"上櫃 {key} 日報成交價量不完整")
            if key in ("prices", "margin"):
                report = [dict(r, market="tpex") for r in report]
            return [], report
        except (SourceError, KeyError, ValueError, TypeError, IndexError) as exc:
            if error is not None:
                raise SourceError(f"上櫃 {key} OpenAPI 及日報均無法讀取：{error}、{exc}") from exc
            # 休市或當日尚未發布時保留原日期，交給上層判定，絕不套用查詢日。
            return rows, []

    # ---------- 每日行情 ----------
    def restrictions(self, market: str, kind: str, start: date, end: date) -> list[Notice]:
        return fetch_restrictions(self, market, kind, start, end)

    def odd_lots(self, market: str, day: date) -> list[dict]:
        from engine.sources.odd_lots import daily_odd_lots
        return daily_odd_lots(self, market, day)

    def daily_prices(self, trade_date: date) -> list[dict]:
        out: list[dict] = []
        site = self._twse_site("daily_all_site", trade_date, table_title="每日收盤行情")
        if site is not None:
            twse_rows, twse_date = site, trade_date
        else:
            twse_rows, twse_date = _rows(self.raw("twse", "daily_all")), None
        for r in twse_rows:
            code = str(pick(r, "Code", "證券代號") or "").strip()
            if not _is_common_stock(code):
                continue
            d = twse_date or parse_tw_date(pick(r, "Date", "日期"))
            if d is None:
                continue
            out.append(
                {
                    "stock_id": code,
                    "name": pick(r, "Name", "證券名稱"),
                    "market": "twse",
                    "date": d,
                    "open": to_number(pick(r, "OpeningPrice", "開盤價")),
                    "high": to_number(pick(r, "HighestPrice", "最高價")),
                    "low": to_number(pick(r, "LowestPrice", "最低價")),
                    "close": to_number(pick(r, "ClosingPrice", "收盤價")),
                    "volume": to_int(pick(r, "TradeVolume", "成交股數")),
                    "turnover": to_number(pick(r, "TradeValue", "成交金額")),
                }
            )
        rows, report = self._tpex_daily("prices", trade_date)
        out.extend(report)
        for r in rows:
            code = pick(r, "SecuritiesCompanyCode", "Code", "代號")
            if not _is_common_stock(code):
                continue
            d = parse_tw_date(pick(r, "Date", "資料日期"))
            if d is None:
                continue
            out.append(
                {
                    "stock_id": code,
                    "name": pick(r, "CompanyName", "Name", "名稱"),
                    "market": "tpex",
                    "date": d,
                    "open": to_number(pick(r, "Open", "開盤")),
                    "high": to_number(pick(r, "High", "最高")),
                    "low": to_number(pick(r, "Low", "最低")),
                    "close": to_number(pick(r, "Close", "收盤")),
                    "volume": to_int(pick(r, "TradingShares", "TradeVolume", "成交股數")),
                    "turnover": to_number(pick(r, "TransactionAmount", "TradeValue", "成交金額", "成交金額(元)")),
                }
            )
        return out

    # ---------- 估值 ----------
    def valuations(self, trade_date: date) -> list[dict]:
        out: list[dict] = []
        for market, code_keys in (("twse", ("Code", "證券代號")), ("tpex", ("SecuritiesCompanyCode", "Code"))):
            if market == "tpex":
                site = None
                rows, report = self._tpex_daily("valuations", trade_date)
                out.extend(report)
            else:
                site = self._twse_site("valuation_site", trade_date)
                rows = site if site is not None else _rows(self.raw(market, "valuation_all"))
            for r in rows:
                code = str(pick(r, *code_keys) or "").strip()
                if not _is_common_stock(code):
                    continue
                d = trade_date if site is not None else parse_tw_date(pick(r, "Date", "資料日期"))
                if d is None:
                    continue  # 沒有日期無法確認是哪一天的資料，寧可不存
                out.append(
                    {
                        "stock_id": code,
                        "date": d,
                        "pe": to_number(pick(r, "PEratio", "PriceEarningRatio", "PERatio", "本益比")),
                        "pb": to_number(pick(r, "PBratio", "PriceBookRatio", "股價淨值比")),
                        "dividend_yield": to_number(pick(r, "DividendYield", "YieldRatio", "殖利率(%)")),
                    }
                )
        return out

    # ---------- 三大法人 ----------
    def market_turnover_month(self, month: date) -> list[dict]:
        """集中市場每日成交金額（含 ETF），一次一個月，寫入 series twse_turnover。"""
        payload = self.raw("twse", "market_turnover", date=month.strftime("%Y%m01"))
        if isinstance(payload, dict) and payload.get("stat") not in (None, "OK"):
            return []
        out = []
        for r in _table(payload):
            d = parse_tw_date(_col(r, "日期"))
            value = to_number(_col(r, "成交金額"))
            if d and value:
                out.append({"series": "twse_turnover", "date": d, "value": value})
        return out

    def institutional_amount(self, trade_date: date) -> list[dict]:
        """上市法人買賣差額（元）。交易日、各列與市場合計均須一致。"""
        stamp = trade_date.strftime("%Y%m%d")
        try:
            payload = self.raw("twse", "institutional_amount", date=stamp)
            if isinstance(payload, dict) and "沒有符合條件" in str(payload.get("stat")):
                return []
            if isinstance(payload, dict) and payload.get("stat") not in (None, "OK"):
                raise SourceError(f"證交所法人金額：{payload.get('stat')}")
            # 月、週報也可能帶有區間第一個交易日的 date，不能誤當成單日。
            if isinstance(payload, dict) and ((payload.get("params") or {}).get("type") not in (None, "day")
                                              or "至" in str(payload.get("title", ""))):
                raise SourceError("證交所法人金額非單日資料")
            return _institutional_amount_rows(payload, trade_date)
        except (SourceError, TypeError, AttributeError) as exc:
            if any(code in str(exc) for code in ("HTTP 429", "429 Too Many Requests", "403 Forbidden")):
                raise
            url = self._url("twse", "institutional_amount_csv", date=stamp)
            try:
                return _institutional_amount_csv(self.http.get_bytes(url), trade_date)
            except (SourceError, UnicodeError, csv.Error) as backup:
                raise SourceError(f"證交所法人金額查核失敗，主檔 {exc}，CSV {backup}") from backup

    def institutional(self, trade_date: date) -> list[dict]:
        out: list[dict] = []
        payload = self.raw("twse", "institutional", date=trade_date.strftime("%Y%m%d"))
        if isinstance(payload, dict) and payload.get("stat") not in (None, "OK"):
            raise SourceError(f"證交所三大法人：{payload.get('stat')}")
        if parse_tw_date(payload.get("date")) != trade_date:
            raise SourceError("證交所三大法人日期不符")
        for r in _table(payload):
            code = str(_col(r, "證券代號") or "").strip()
            if not _is_common_stock(code):
                continue
            out.append(
                {
                    "stock_id": code,
                    "date": trade_date,
                    "foreign_net": to_int(_col(r, "外陸資買賣超股數")),
                    "trust_net": to_int(_col(r, "投信買賣超股數")),
                    "dealer_net": to_int(_col(r, "自營商買賣超股數", exclude=("外資", "自行", "避險"))),
                }
            )
        rows, report = self._tpex_daily("institutional", trade_date)
        out.extend(report)
        for r in rows:
            if parse_tw_date(r.get("Date")) != trade_date:
                continue
            code = pick(r, "SecuritiesCompanyCode", "Code")
            if not _is_common_stock(code):
                continue
            out.append(
                {
                    "stock_id": code,
                    "date": trade_date,
                    "foreign_net": to_int(
                        pick(r, "Foreign Investors include Mainland Area Investors (Foreign Dealers excluded)-Difference")
                        or _col(r, "foreign", "difference", exclude=("dealer", "total"))
                    ),
                    "trust_net": to_int(_col(r, "trust", "difference")),
                    "dealer_net": to_int(
                        _col(r, "dealers", "difference", exclude=("foreign", "proprietary", "hedge"))
                    ),
                }
            )
        return out

    # ---------- 融資融券 ----------
    def _twse_margin_site(self, trade_date: date) -> list[dict] | None:
        """證交所網站版融資融券彙總（當天晚間公布）；還沒公布或格式不符時回傳 None。"""
        try:
            payload = self.raw("twse", "margin_site", date=trade_date.strftime("%Y%m%d"))
        except SourceError:
            return None
        if not isinstance(payload, dict) or payload.get("stat") != "OK" \
                or str(payload.get("date")) != trade_date.strftime("%Y%m%d"):
            return None
        for table in payload.get("tables") or []:
            fields = table.get("fields") or []
            if "融資融券彙總" not in str(table.get("title")) or fields.count("今日餘額") < 2:
                continue
            first = fields.index("今日餘額")
            second = fields.index("今日餘額", first + 1)
            out = []
            for row in table.get("data") or []:
                code = str(row[0]).strip()
                if _is_common_stock(code) and len(row) > second:
                    out.append({"stock_id": code, "date": trade_date, "market": "twse",
                                "margin_balance": to_int(row[first]), "short_balance": to_int(row[second])})
            return out or None
        return None

    def margin(self, trade_date: date) -> list[dict]:
        """融資融券。上市先用證交所網站版（當天晚間公布）；還沒公布時改用 OpenAPI，
        OpenAPI 沒有日期欄位，以 OpenAPI 每日行情的日期標記（通常是前一交易日），不會把舊資料標成今天。"""
        out: list[dict] = []
        site = self._twse_margin_site(trade_date)
        if site:
            out.extend(site)
        markets = (("tpex", ("SecuritiesCompanyCode", "Code")),) if site else \
            (("twse", ("Code", "股票代號")), ("tpex", ("SecuritiesCompanyCode", "Code")))
        for market, code_keys in markets:
            fallback = self.openapi_date() if market == "twse" else None
            if market == "tpex":
                rows, report = self._tpex_daily("margin", trade_date)
                out.extend(report)
            else:
                rows = _rows(self.raw(market, "margin_all"))
            for r in rows:
                code = str(pick(r, *code_keys) or "").strip()
                if not _is_common_stock(code):
                    continue
                d = parse_tw_date(pick(r, "Date")) or fallback
                if d is None:
                    continue
                out.append(
                    {
                        "stock_id": code,
                        "date": d,
                        "market": market,
                        "margin_balance": to_int(
                            pick(r, "融資今日餘額", "MarginPurchaseBalance", "MarginPurchaseTodayBalance")
                        ),
                        "short_balance": to_int(pick(r, "融券今日餘額", "ShortSaleBalance", "ShortSaleTodayBalance")),
                    }
                )
        return out

    # ---------- 借券賣出餘額 ----------
    def securities_lending(self, trade_date: date) -> list[dict]:
        """借券賣出餘額（股）。上市用證交所網站版（當天），上櫃用櫃買 OpenAPI；日期不是 trade_date 的不收。"""
        out: list[dict] = []
        payload = self.raw("twse", "sbl_site", date=trade_date.strftime("%Y%m%d"))
        ymd = trade_date.strftime("%Y%m%d")
        if isinstance(payload, dict) and payload.get("stat") == "OK" and str(payload.get("date")) == ymd:
            fields = payload.get("fields") or []
            for row in payload.get("data") or []:
                if not row or len(row) < len(fields):
                    continue
                code = str(row[0]).strip()
                if _is_common_stock(code):
                    balance = _sbl_balance(fields, row, "twse")
                    if balance is not None:
                        out.append({"stock_id": code, "date": trade_date, "sbl_balance": balance})
        rows, report = self._tpex_daily("sbl", trade_date)
        out.extend(report)
        for r in rows:
            code = str(pick(r, "SecuritiesCompanyCode") or "").strip()
            if not _is_common_stock(code) or parse_tw_date(pick(r, "Date")) != trade_date:
                continue
            balance = to_int(pick(r, "SecuritiesBorrowingBalanceOfTheMarketDay"))
            if balance is not None and balance >= 0:
                out.append({"stock_id": code, "date": trade_date, "sbl_balance": balance})
        return out

    def _mops_rows(self, market: str, key: str) -> list[dict]:
        """公開資訊觀測站整批資料。僅在交易所讀取失敗時讀相同表號的政府開放資料。"""
        try:
            payload = self.raw(market, key)
        except SourceError:
            return self._mops_csv(market, key)
        return _rows(payload)

    def _mops_csv(self, market: str, key: str) -> list[dict]:
        suffix = {"twse": "L", "tpex": "O"}[market]
        url = self.settings.sources["mops"]["csv"][key].format(market=suffix)
        fields = {
            "pledge": {"百分比", "公司名稱"},
            "company_info": {"公司代號", "公司簡稱", "產業別", "實收資本額", "普通股每股面額",
                             "上市日期" if market == "twse" else "上櫃日期"},
            "month_revenue_all": {"公司代號", "資料年月", "營業收入-當月營收", "產業別",
                                  "營業收入-去年同月增減(%)", "累計營業收入-前期比較增減(%)"},
        }[key]
        try:
            text = self.http.get_bytes(url).decode("utf-8-sig")
            reader = csv.DictReader(io.StringIO(text, newline=""), strict=True)
            header = reader.fieldnames or []
            if not (fields | {"出表日期"}) <= set(header) or len(header) != len(set(header)):
                raise SourceError(f"{market} {key} CSV 欄位異常")
            rows = list(reader)
            if not rows or any(None in r or None in r.values() for r in rows):
                raise SourceError(f"{market} {key} CSV 欄數異常或缺少資料")
        except (UnicodeDecodeError, csv.Error) as exc:
            raise SourceError(f"{market} {key} CSV 格式異常") from exc
        days = {parse_tw_date(r["出表日期"]) for r in rows}
        if len(days) != 1 or None in days or next(iter(days)) > datetime.now(TZ).date():
            raise SourceError(f"{market} {key} CSV 出表日期異常")
        if "公司代號" in fields and len({r["公司代號"].strip() for r in rows}) != len(rows):
            raise SourceError(f"{market} {key} CSV 含重複公司")
        return rows

    # ---------- 董監質押比 ----------
    def pledge_month(self, market: str, month: date) -> tuple[dict[str, float], date]:
        from engine.sources.pledges import pledge_month

        return pledge_month(self, market, month)

    def pledge_ratios(self) -> tuple[dict[str, float], date]:
        """董監質權設定占持有股數彙總表：每列是一個級距，公司名稱欄是「代號 名稱 比例」多行文字。"""
        ratios: dict[str, float] = {}
        as_of: date | None = None
        for market in ("twse", "tpex"):
            before = len(ratios)
            for r in self._mops_rows(market, "pledge"):
                d = parse_tw_date(pick(r, "出表日期", "Date"))
                if d is None or (as_of is not None and d != as_of):
                    raise SourceError("董監質押彙總表日期缺漏或不一致")
                as_of = d
                text = str(pick(r, "公司名稱", "CompanyName") or "")
                for line in text.splitlines():
                    parts = line.split()
                    if parts and _is_common_stock(parts[0]):
                        pct = to_number(parts[-1]) if len(parts) >= 3 else None
                        if pct is None or not 0 <= pct <= 100 or parts[0] in ratios:
                            raise SourceError(f"董監質押彙總表比例異常或公司重複 {parts[0]}")
                        ratios[parts[0]] = pct
            if len(ratios) == before or as_of is None:
                raise SourceError(f"{market} 董監質押彙總表查無資料")
        return ratios, as_of

    # ---------- 公司資料與交易狀態 ----------
    def companies(self) -> list[dict]:
        out: list[dict] = []
        for market in ("twse", "tpex"):
            for r in self._mops_rows(market, "company_info"):
                code = pick(r, "公司代號", "Code", "SecuritiesCompanyCode")
                if not _is_common_stock(code):
                    continue
                out.append(
                    {
                        "stock_id": code,
                        "name": pick(r, "公司簡稱", "Name", "CompanyAbbreviation"),
                        "market": market,
                        "industry": industry_name(pick(r, "產業別", "SecuritiesIndustryCode")),
                        "listed_date": parse_tw_date(pick(r, "上市日期", "上櫃日期", "DateOfListing")),
                        "shares": shares_outstanding(
                            pick(r, "實收資本額", "Paidin.Capital.NTDollars"),
                            pick(r, "普通股每股面額", "ParValueOfCommonStock"),
                        ),
                    }
                )
        return out

    def status_flags(self, trade_date: date | None = None, *,
                     only: set[tuple[str, str]] | None = None) -> dict[str, set[str]]:
        """各市場的三份公告獨立驗證。整份檢查成功才可以移除舊標記。"""
        flags: dict[str, set[str]] = {}
        self.confirmed_status = set()
        self.last_errors = []
        for market, title in (("twse", "上市"), ("tpex", "上櫃")):
            for kind, name in (("disposition", "處置股"), ("attention", "注意股"), ("full_delivery", "全額交割股")):
                if only is not None and (market, kind) not in only:
                    continue
                try:
                    matches = self._current_status(market, kind, trade_date)
                except (SourceError, AttributeError, ValueError, KeyError, IndexError, TypeError) as exc:
                    self.last_errors.append(f"{title}{name}：{exc}")
                    continue
                self.confirmed_status.add((market, kind))
                for code in matches:
                    flags.setdefault(code, set()).add(kind)
        if self.last_errors and not self.confirmed_status:
            raise SourceError("；".join(self.last_errors))
        return flags

    def _current_status(self, market: str, kind: str, trade_date: date | None) -> set[str]:
        mode = market == "tpex" and kind == "full_delivery"
        rows = _rows(self.raw(market, "trading_mode" if mode else kind))
        if not rows:
            raise SourceError("缺少有效公告")
        matches = set()
        for raw in rows:
            row = _strip_keys(raw)
            code = str(pick(row, "SecuritiesCompanyCode", "Code", "證券代號") or "").strip()
            if not code:
                raise SourceError("公告缺證券代號")
            if mode:
                if "AlteredTrading" not in row:
                    raise SourceError("缺少變更交易欄位")
                if not _is_yes(row["AlteredTrading"]):
                    continue
            if kind == "disposition":
                period = pick(row, "DispositionPeriod", "處置期間")
                if not period:
                    raise SourceError("缺少處置期間")
                if not _in_period(period, trade_date):
                    continue
            if _is_common_stock(code):
                matches.add(code)
        return matches

    # ---------- 第 4 階段：重大訊息、事件、休市日 ----------
    def announcements(self) -> list[dict]:
        """上市＋上櫃每日重大訊息（官方只提供最近一日）。"""
        out: list[dict] = []
        for market, code_keys in (("twse", ("公司代號", "Code")), ("tpex", ("SecuritiesCompanyCode", "公司代號"))):
            for r in _rows(self.raw(market, "announcements")):
                r = _strip_keys(r)
                code = str(pick(r, *code_keys) or "").strip()
                if not _is_common_stock(code):
                    continue
                title = " ".join(str(pick(r, "主旨", "Subject") or "").split())
                if not title:
                    continue
                out.append(
                    {
                        "stock_id": code,
                        "published_at": _tw_datetime(pick(r, "發言日期"), pick(r, "發言時間")),
                        "source": f"{market}_announcement",
                        "title": title,
                        "body": str(pick(r, "說明") or "").strip()[:4000] or None,
                        "url": None,
                    }
                )
        return out

    def mops_announcements(self, day: date) -> list[dict]:
        """公開資訊觀測站當日重大訊息（上市＋上櫃全部，含前一日 17:30 以後）。"""
        cfg = self.settings.sources["mops"]
        payload = {"year": str(day.year - 1911), "month": f"{day.month:02d}", "day": f"{day.day:02d}"}
        resp = self.http.post_json(cfg["announcements"], payload)
        if not isinstance(resp, dict) or resp.get("code") != 200:
            raise SourceError(f"公開資訊觀測站回應異常：{str(resp)[:120]}")
        out: list[dict] = []
        for row in (resp.get("result") or {}).get("data") or []:
            if not isinstance(row, list) or len(row) < 5:
                continue
            code = str(row[2]).strip()
            params = row[5].get("parameters") if len(row) > 5 and isinstance(row[5], dict) else None
            if not _is_common_stock(code) or (params and params.get("marketKind") not in ("sii", "otc")):
                continue  # 只留上市、上櫃普通股
            title = " ".join(str(row[4] or "").split())
            if not title:
                continue
            out.append({
                "stock_id": code,
                "published_at": _tw_datetime(row[0], str(row[1]).replace(":", "")),
                "source": "mops",
                "title": title,
                "body": None,
                "url": None,
                "detail_params": params,
            })
        return out

    def mops_detail(self, params: dict) -> str | None:
        """重大訊息明細的「說明」欄。"""
        resp = self.http.post_json(self.settings.sources["mops"]["announcement_detail"], params)
        result = (resp or {}).get("result") or {}
        titles = [t.get("main") for t in result.get("titles") or []]
        rows = result.get("data") or []
        if not rows or "說明" not in titles:
            return None
        text = rows[0][titles.index("說明")]
        return str(text).strip()[:4000] or None

    def conferences(self, market: str, month: date) -> list[dict]:
        from engine.sources.conferences import conference_form, parse_conferences

        url = self.settings.sources["mops"]["conferences"]
        html = self.http.post_form(url, conference_form(market, month))
        return parse_conferences(html, market, month)

    def ex_dividend_events(self) -> list[dict]:
        out: list[dict] = []
        for r in _rows(self.raw("twse", "ex_dividend")):
            code = str(pick(r, "Code") or "").strip()
            d = parse_tw_date(pick(r, "Date"))
            if _is_common_stock(code) and d:
                out.append({"stock_id": code, "date": d, "event_type": "除權息", "note": f"除{pick(r, 'Exdividend') or ''}"})
        for r in _rows(self.raw("tpex", "ex_dividend")):
            code = str(pick(r, "SecuritiesCompanyCode") or "").strip()
            d = parse_tw_date(pick(r, "ExRrightsExDividendDate"))
            if _is_common_stock(code) and d:
                out.append({"stock_id": code, "date": d, "event_type": "除權息", "note": pick(r, "ExRrightsExDividend")})
        return out

    def shareholder_meetings(self) -> list[dict]:
        out: list[dict] = []
        for market in ("twse", "tpex"):
            for r in _rows(self.raw(market, "shareholder_meetings")):
                r = _strip_keys(r)
                code = str(pick(r, "公司代號") or "").strip()
                d = parse_tw_date(pick(r, "開會日期"))
                if _is_common_stock(code) and d:
                    kind = pick(r, "股東常(臨時)會") or "常會"
                    out.append({"stock_id": code, "date": d, "event_type": "股東會", "note": f"股東{kind}"})
        return out

    def month_revenue(self) -> list[dict]:
        """上市＋上櫃最新一期月營收彙總（全市場一次取得）：年增率、累計年增率。"""
        out: list[dict] = []
        for market in ("twse", "tpex"):
            for r in self._mops_rows(market, "month_revenue_all"):
                code = str(pick(r, "公司代號") or "").strip()
                if not _is_common_stock(code):
                    continue
                out.append({
                    "stock_id": code,
                    "period": str(pick(r, "資料年月") or ""),
                    "issued": parse_tw_date(pick(r, "出表日期")),
                    "industry": pick(r, "產業別"),
                    "revenue": to_number(pick(r, "營業收入-當月營收")),
                    "month_yoy": to_number(pick(r, "營業收入-去年同月增減(%)")),
                    "cum_yoy": to_number(pick(r, "累計營業收入-前期比較增減(%)")),
                })
        return out

    def holidays(self) -> set[date]:
        """休市日（不含「開始交易日」「最後交易日」等仍有交易的日子）。"""
        out: set[date] = set()
        for r in _rows(self.raw("twse", "holidays")):
            d = parse_tw_date(pick(r, "Date"))
            text = f"{pick(r, 'Name') or ''}{pick(r, 'Description') or ''}"
            if d and "開始交易" not in text and "最後交易" not in text:
                out.add(d)
        return out

    def taiex_month(self, month: date) -> list[dict]:
        """發行量加權股價指數，一次一個月。

        收盤寫入 series taiex；開盤、最高、最低另存 taiex_open／taiex_high／taiex_low（每日盤勢總結判斷盤型用）。
        """
        payload = self.raw("twse", "taiex_history", date=month.strftime("%Y%m01"))
        if isinstance(payload, dict) and payload.get("stat") not in (None, "OK"):
            return []
        out = []
        for r in _table(payload):
            d = parse_tw_date(_col(r, "日期"))
            close = to_number(_col(r, "收盤指數"))
            if not (d and close):
                continue
            out.append({"series": "taiex", "date": d, "value": close})
            for series, label in (("taiex_open", "開盤指數"), ("taiex_high", "最高指數"), ("taiex_low", "最低指數")):
                value = to_number(_col(r, label))
                if value:
                    out.append({"series": series, "date": d, "value": value})
        return out


def _strip_keys(row: dict) -> dict:
    """官方欄位名稱偶有前後空白（例如「主旨 」）。"""
    return {str(k).strip(): v for k, v in row.items()}


def _is_yes(value: Any) -> bool:
    return str(value or "").strip().upper() in {"Y", "Ｙ", "是"}


def _tw_datetime(day: Any, hhmmss: Any) -> datetime:
    d = parse_tw_date(day) or datetime.now(TZ).date()
    t = str(hhmmss or "0").strip().zfill(6)[-6:]
    try:
        clock = time(int(t[:2]), int(t[2:4]), int(t[4:]))
    except ValueError:
        clock = time(0)
    return datetime.combine(d, clock, tzinfo=TZ)


def _in_period(text: Any, on: date | None) -> bool:
    """處置期間如「115/11/09～115/11/13」或「1151105~1151111」；無法解析時視為有效。"""
    if on is None or not text:
        return True
    parts = re.split(r"[~～]", str(text))
    if len(parts) != 2:
        return True
    start, end = parse_tw_date(parts[0].strip()), parse_tw_date(parts[1].strip())
    if not start or not end:
        return True
    return start <= on <= end
