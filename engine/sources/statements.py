"""公開資訊觀測站的月營收、季度 iXBRL。金額統一為元，EPS 為元／股。"""

from __future__ import annotations

import re
from calendar import monthrange
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from html import unescape

from engine.sources.common import SourceError, parse_tw_date, to_int
from engine.sources.exchanges import _is_common_stock


class StatementUnavailable(SourceError):
    """來源明示沒有同口徑申報。與下載失敗、格式異動區分，舊報表可保留空白。"""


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


def parse_revenue_archive(body: bytes, market: str, year: int, month: int) -> list[dict]:
    html = decode_tw(body)
    title = {"twse": "上市", "tpex": "上櫃"}[market]
    if not re.search(rf"{title}公司{year-1911}年0?{month}月份", html) or "營業收入統計表" not in html:
        raise SourceError(f"{title}月營收期別不符 {year}-{month:02d}")
    rows = {}
    for match in re.finditer(r"<tr\b[^>]*>\s*<td\b[^>]*>\s*(\d{4})\s*</td>\s*<td\b[^>]*>[^<]*</td>"
                             r"\s*<td\b[^>]*>\s*([^<]*)</td>", html, re.I):
        sid, raw = match.groups()
        value = to_int(unescape(raw))
        if not _is_common_stock(sid) or value is None:
            continue
        rows[sid] = {"stock_id": sid, "period_type": "month", "period": f"{year}-{month:02d}",
                     "published_date": revenue_published_date(year, month), "metrics": {"revenue": value * 1000}}
    if not rows:
        raise SourceError(f"{title}月營收查無有效欄位")
    return list(rows.values())


def revenue_archive(exchange, market: str, month: date, part: int = 0) -> list[dict]:
    url = exchange.settings.sources["mops"]["revenue"].format(
        market={"twse": "sii", "tpex": "otc"}[market], year=month.year - 1911, month=month.month, part=part)
    return parse_revenue_archive(exchange.http.get_bytes(url), market, month.year, month.month)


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
