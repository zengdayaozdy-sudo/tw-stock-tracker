"""公開資訊觀測站的月營收、季度 iXBRL。金額統一為元，EPS 為元／股。"""

from __future__ import annotations

import re
from calendar import monthrange
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from html import unescape

from engine.sources.common import SourceError, parse_tw_date, to_int
from engine.sources.exchanges import _is_common_stock


class StatementUnavailable(SourceError):
    """來源明示沒有同口徑申報。與下載失敗、格式異動區分，舊報表可保留空白。"""


class VoluntaryDisclosure(StatementUnavailable):
    """非強制申報，資料庫保留空白。"""


def revenue_published_date(year: int, month: int) -> date:
    return date(year + (month == 12), month % 12 + 1, 10)


def quarter_published_date(period_end: date) -> date:
    """季報的預設可用日。若原檔的核閱或查核日更晚，由 quarter_row 延後。"""
    y = period_end.year
    return {3: date(y, 5, 15), 6: date(y, 8, 14), 9: date(y, 11, 14), 12: date(y + 1, 3, 31)}[period_end.month]


def decode_tw(body: bytes) -> str:
    try:
        return body.decode("utf-8-sig")
    except UnicodeDecodeError:
        return body.decode("cp950", errors="replace")


def parse_revenue_archive(body: bytes, market: str, year: int, month: int, *, previous: bool = False) -> list[dict]:
    html = decode_tw(body)
    title = {"twse": "上市", "tpex": "上櫃"}[market]
    if not re.search(rf"{title}公司{year-1911}年0?{month}月份", html) or "營業收入統計表" not in html:
        raise SourceError(f"{title}月營收期別不符 {year}-{month:02d}")
    # 次月才得知的數值只回填所屬月份，保留出處那一期的可用日。
    period = date(year, month, 1)
    before_amount = r"<tr\b[^>]*>\s*<td\b[^>]*>\s*(\d{4})\s*</td>\s*<td\b[^>]*>[^<]*</td>"
    if previous:
        labels = "".join(unescape(re.sub(r"<[^>]*>", "", html)).split())
        if "公司代號公司名稱當月營收上月營收去年當月營收" not in labels:
            raise SourceError(f"{title}上月營收欄位不符")
        before_amount += r"\s*<td\b[^>]*>[^<]*</td>"
        period -= timedelta(days=1)
    rows = {}
    for match in re.finditer(before_amount + r"\s*<td\b[^>]*>\s*([^<]*)</td>", html, re.I):
        sid, raw = match.groups()
        value = to_int(unescape(raw))
        if not _is_common_stock(sid) or value is None:
            continue
        if sid in rows and rows[sid]["metrics"]["revenue"] != value * 1000:
            raise SourceError(f"{sid} 月營收出現不同數值")
        rows[sid] = {"stock_id": sid, "period_type": "month", "period": period.strftime("%Y-%m"),
                     "published_date": revenue_published_date(year, month), "metrics": {"revenue": value * 1000}}
    if not rows:
        raise SourceError(f"{title}月營收查無有效欄位")
    return list(rows.values())


def revenue_archive(exchange, market: str, month: date, part: int = 0, *, previous: bool = False) -> list[dict]:
    url = exchange.settings.sources["mops"]["revenue"].format(
        market={"twse": "sii", "tpex": "otc"}[market], year=month.year - 1911, month=month.month, part=part)
    return parse_revenue_archive(exchange.http.get_bytes(url), market, month.year, month.month, previous=previous)


def parse_company_revenue(payload: dict, sid: str, month: date) -> dict:
    """單一公司月營收。本月新台幣為仟元，外國公司另列功能性貨幣。"""
    if not _is_common_stock(sid) or not isinstance(payload, dict):
        raise SourceError("月營收公司代號或回應格式錯誤")
    if payload.get("result") is None:
        if payload.get("code") == 406 and payload.get("message") == "查無相符資料":
            raise StatementUnavailable(f"{sid} 查無 {month:%Y-%m} 月營收")
        if payload.get("code") == 500 and payload.get("message") == "本項目對發行臺灣存託憑證之公司屬自願申報":
            raise VoluntaryDisclosure(f"{sid} 存託憑證自願申報")
    if payload.get("code") != 200 or not isinstance(payload.get("result"), dict):
        raise SourceError(f"{sid} 月營收查詢未成功")
    result = payload["result"]
    if str(result.get("yymm")) != f"{month.year - 1911}{month.month:02d}":
        raise SourceError(f"{sid} 月營收期別不符")
    if not result.get("companyAbbreviation") or str(result.get("companyId", sid)) != sid:
        raise SourceError(f"{sid} 月營收公司資料不符")
    titles = result.get("titles")
    if (not isinstance(titles, list) or len(titles) != 2 or not all(isinstance(t, dict) for t in titles)
            or titles[0].get("main") != "項目" or titles[1].get("main") not in {"營業收入淨額", "合併營業收入淨額"}):
        raise SourceError(f"{sid} 月營收表頭不符")
    sub = titles[1].get("sub")
    if not isinstance(sub, list) or not all(isinstance(t, dict) for t in sub):
        raise SourceError(f"{sid} 月營收幣別不明")
    names = [t.get("main") for t in sub]
    if names and names.count("新台幣") != 1:
        raise SourceError(f"{sid} 月營收缺少唯一新台幣欄位")
    data = result.get("data")
    if not isinstance(data, list):
        raise SourceError(f"{sid} 月營收缺資料表")
    rows = [row for row in data if isinstance(row, list) and row and row[0] == "本月"]
    if len(rows) != 1 or len(rows[0]) != 1 + max(1, len(names)):
        raise SourceError(f"{sid} 月營收本月欄位不符")
    column = 1 + names.index("新台幣") if names else 1
    raw = str(rows[0][column]).strip()
    if not re.fullmatch(r"[+-]?(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)", raw):
        raise SourceError(f"{sid} 月營收金額不明")
    return {"stock_id": sid, "period_type": "month", "period": month.strftime("%Y-%m"),
            "published_date": revenue_published_date(month.year, month.month),
            "metrics": {"revenue": int(raw.replace(",", "")) * 1000}}


def company_revenue(exchange, sid: str, month: date) -> dict:
    if not _is_common_stock(sid):
        raise SourceError("月營收公司代號錯誤")
    url = exchange.settings.sources["mops"]["revenue_company"]
    fields = {"companyId": sid, "dataType": "2", "year": str(month.year - 1911),
              "month": str(month.month), "subsidiaryCompanyId": ""}
    return parse_company_revenue(exchange.http.post_json(url, fields), sid, month)


# 名稱只接受對應會計科目。金融業沒有一般製造業的毛利／營業成本時保留缺值。
BALANCE = {
    "TotalAssets": ("Assets",),
    "Liabilities": ("Liabilities",),
    "Equity": ("Equity",),
    "Inventories": ("Inventories",),
    "ContractLiabilitiesCurrent": ("CurrentContractLiabilities", "ContractLiabilitiesCurrent"),
    "ContractLiabilitiesNoncurrent": ("NoncurrentContractLiabilities", "ContractLiabilitiesNoncurrent"),
    "CurrentAssets": ("CurrentAssets",),
    "CurrentLiabilities": ("CurrentLiabilities",),
    "CashAndCashEquivalents": ("CashAndCashEquivalents",),
    "AccountsReceivableNet": ("AccountsReceivableNet",),
    "CapitalStock": ("CapitalStock",),
}
FLOWS = {
    "EPS": ("BasicEarningsLossPerShare",),
    "Revenue": ("Revenue", "OperatingRevenue"),
    # 金融業損益表 4XXXX 淨收益。須核對完整標籤，避免把其他產業的淨利當成營收。
    "NetRevenue": ("tifrs-bsci-fh:NetIncomeLoss", "tifrs-bsci-basi:NetIncome"),
    "CostOfGoodsSold": ("OperatingCosts", "CostOfSales"),
    "GrossProfit": ("GrossProfitLossFromOperations", "GrossProfit"),
    "OperatingIncome": ("ProfitLossFromOperatingActivities",),
    "IncomeAfterTaxes": ("ProfitLoss",),
    # 銀行業主表同時列 61001（繼續營業單位）與 64001（本期），標籤尾端相同。
    # 優先採用與 IncomeTaxExpenseContinuingOperations 對應的 61001。
    "PreTaxIncome": ("ProfitLossBeforeTax", "tifrs-bsci-basi:ProfitLossBeforeTax"),
    "OperatingExpenses": ("OperatingExpenses",),
    "TAX": ("IncomeTaxExpenseContinuingOperations",),
}
_TAGS = {t for names in (*BALANCE.values(), *FLOWS.values()) for t in names}
_FACT = re.compile(r"<ix:(nonFraction|nonNumeric)\b([^>]*)>([^<>]*)</ix:\1>", re.I)
_ATTR = re.compile(r"""([\w:-]+)\s*=\s*["']([^"']*)["']""")
_ID = {"CompanyID", "Year", "Quarter"}


@dataclass
class Report:
    stock_id: str
    end: date
    balance: dict[str, Decimal]
    quarter: dict[str, Decimal]
    ytd: dict[str, Decimal]
    reviewed: date | None = None


def _pick(facts, mapping) -> dict[str, Decimal]:
    out = {}
    for key, tags in mapping.items():
        for tag in tags:
            if tag in facts:
                out[key] = facts[tag]
                break
    return out


def parse_report(body: bytes, sid: str, year: int, q: int) -> Report:
    """只採主表該期的期末、當季及年初至今欄，排除比較期、部門及附註維度。"""
    end = date(year, 3 * q, monthrange(year, 3 * q)[1])
    instant = f"AsOf{end:%Y%m%d}"
    ytd = f"From{year}0101To{end:%Y%m%d}"
    single = f"From{year}{3*q-2:02d}01To{end:%Y%m%d}"
    values = {ctx: {} for ctx in (instant, single, ytd)}
    info = {}
    reviewed = None
    for kind, attrs, raw in _FACT.findall(decode_tw(body)):
        fields = dict(_ATTR.findall(attrs))
        name = fields.get("name", "")
        if name.startswith("tifrs-SCF:"):
            continue  # 現金流量表起點可能與損益表稅前損益不同
        tag = name if name in _TAGS else name.split(":")[-1]
        # 部分申報以 HTML 存檔，屬性名已轉為小寫。科目、期間及單位的值仍須精確符合。
        ctx = fields.get("contextRef", fields.get("contextref"))
        # 會計師核閱或查核日是可用日下限。日期與其專屬期間須相符，排除比較期。
        if name == "tifrs-ar:ReviewAuditDate" and kind.lower() == "nonnumeric":
            day = parse_tw_date(raw)
            if day and day > end and ctx == f"AsOf{day:%Y%m%d}" and (reviewed is None or day > reviewed):
                reviewed = day
            continue
        if ctx not in values:
            continue
        if tag in _ID and ctx == ytd and kind.lower() == "nonnumeric":
            info[tag] = raw.strip()
            continue
        if tag not in _TAGS or kind.lower() != "nonfraction":
            continue
        expected = "EarningsPerShare" if tag == "BasicEarningsLossPerShare" else "TWD"
        if fields.get("unitRef", fields.get("unitref")) != expected or fields.get("scale", "0") not in {"0", "3", "6"}:
            continue
        try:
            value = Decimal(unescape(raw).strip().replace(",", "")) * 10 ** int(fields.get("scale", 0))
        except InvalidOperation:
            continue
        if not value.is_finite():
            continue
        if fields.get("sign") == "-":
            value = -abs(value)
        if tag in values[ctx] and values[ctx][tag] != value:
            raise SourceError(f"{sid} {year}Q{q} 財報科目衝突 {tag}")
        values[ctx][tag] = value
    if info != {"CompanyID": sid, "Year": str(year), "Quarter": str(q)}:
        raise SourceError(f"{sid} {year}Q{q} 財報公司代號或期別不符")
    balance = _pick(values[instant], BALANCE)
    if not {"TotalAssets", "Liabilities", "Equity"} <= balance.keys():
        raise SourceError(f"{sid} {year}Q{q} 資產負債表不完整")
    if abs(balance["TotalAssets"] - balance["Liabilities"] - balance["Equity"]) > 1000:
        raise SourceError(f"{sid} {year}Q{q} 資產與負債加權益不符")
    return Report(sid, end, balance, _pick(values[single], FLOWS), _pick(values[ytd], FLOWS), reviewed)


def quarter_row(report: Report, previous: Report | None = None) -> dict:
    year, q = report.end.year, report.end.month // 3
    flow = report.quarter.copy()
    available = max(quarter_published_date(report.end), report.reviewed or report.end)
    if previous is not None:
        if (previous.stock_id, previous.end.year, previous.end.month) != (report.stock_id, year, report.end.month - 3):
            raise SourceError("累計財報缺少同公司同年上一季")
        derived = (report.ytd.keys() & previous.ytd.keys()) - flow.keys()
        if derived and previous.reviewed:
            available = max(available, previous.reviewed)
        for key in derived:
            flow[key] = report.ytd[key] - previous.ytd[key]
    if "IncomeAfterTaxes" not in flow or "EPS" not in flow:
        raise SourceError(f"{report.stock_id} {year}Q{q} 缺少單季稅後損益或每股盈餘")
    metrics = {k: float(v) if k == "EPS" else int(v) for k, v in (report.balance | flow).items()}
    return {"stock_id": report.stock_id, "period_type": "quarter", "period": f"{year}Q{q}",
            "published_date": available, "metrics": metrics}


def fetch_quarter(exchange, sid: str, period: str, cache: dict | None = None, *, cache_only: bool = False) -> dict:
    """優先合併報表，無合併申報才讀個別報表。年報與前三季須使用同一報表類型。"""
    y, q = map(int, period.split("Q"))
    cache = {} if cache is None else cache

    def load(quarter, report_type):
        key = (sid, y, quarter, report_type)
        if key not in cache:
            if cache_only:
                return None
            body = exchange.http.get_bytes(exchange.settings.sources["mops"]["quarter"],
                                           {"step": 1, "CO_ID": sid, "SYEAR": y,
                                            "SSEASON": quarter, "REPORT_ID": report_type})
            if not re.search(rb"<ix:nonFraction\b", body, re.I):
                empty = ("查無", "無資料", "無符合", "未查得", "檔案不存在")
                if any(s in decode_tw(body) for s in empty):
                    return None
                raise SourceError(f"{sid} {y}Q{quarter} 未取得有效財報")
            cache[key] = parse_report(body, sid, y, quarter)
        return cache[key]

    for report_type in ("C", "A"):
        report = load(q, report_type)
        if report:
            need_prev = q > 1 and not {"EPS", "IncomeAfterTaxes"} <= report.quarter.keys()
            prev = load(q - 1, report_type) if need_prev else None
            if need_prev and prev is None:
                raise StatementUnavailable(f"{sid} {period} 缺少同一報表類型的上一季累計")
            return quarter_row(report, prev)
    raise StatementUnavailable(f"{sid} {period} 查無財報")
