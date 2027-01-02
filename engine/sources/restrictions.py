"""上市櫃交易限制。依公告日和生效期間還原收盤能知道的狀態。"""

from __future__ import annotations

import re
from datetime import date
from typing import NamedTuple

from engine.sources.common import SourceError, parse_tw_date

MARKETS = ("twse", "tpex")
KINDS = ("attention", "disposition", "full_delivery")


class Notice(NamedTuple):
    stock_id: str
    announced: date
    start: date
    end: date


def request_args(settings, market: str, kind: str, start: date, end: date) -> tuple[str, dict]:
    if market not in MARKETS or kind not in KINDS or end < start or (kind == "full_delivery" and start != end):
        raise ValueError("交易狀態範圍不符")
    url = settings.sources["archive"]["restrictions"][market][kind]
    fmt = "%Y%m%d" if market == "twse" else "%Y/%m/%d"
    params = {"response": "json"}
    if kind == "full_delivery":
        params["date"] = start.strftime(fmt)
    else:
        params.update(startDate=start.strftime(fmt), endDate=end.strftime(fmt))
        if market == "twse":
            params.update(querytype="1" if kind == "attention" else "3", stockNo="", selectType="", sortKind="DATE")
            if kind == "disposition":
                params.update(proceType="", remarkType="")
        else:
            params.update(type="all", code="", cate="", order="date")
            if kind == "disposition":
                params.update(reason="-1", measure="-1")
    return url, params


def _table(payload: dict, market: str, kind: str, start: date, end: date) -> dict:
    if not isinstance(payload, dict) or str(payload.get("stat")).upper() != "OK":
        raise SourceError("交易狀態查詢沒有有效回應")
    if market == "tpex":
        days = f"{start:%Y%m%d}" if kind == "full_delivery" else f"{start:%Y%m%d}~{end:%Y%m%d}"
        tables = payload.get("tables")
        if payload.get("date") != days or not isinstance(tables, list) or len(tables) != 1:
            raise SourceError("上櫃交易狀態日期或資料表不符")
        report = tables[0]
    else:
        report = payload
        if kind == "full_delivery":
            if start != end or parse_tw_date(report.get("date")) != start:
                raise SourceError("上市變更交易日期不符")
        else:
            labels = re.findall(r"\d{3,4}[年/]\d{1,2}[月/]\d{1,2}日?", str(report.get("title")))
            if list(map(parse_tw_date, labels)) != [start, end]:
                raise SourceError("上市交易公告查詢區間不符")
    if not isinstance(report, dict) or not isinstance(report.get("fields"), list):
        raise SourceError("交易狀態表頭不符")
    data = report.get("data")
    if (not isinstance(data, list) or not data
            or str(report.get("totalCount", report.get("total", len(data)))) != str(len(data))):
        raise SourceError("交易狀態明細數量不符")
    if any(not isinstance(row, list) or len(row) != len(report["fields"]) for row in data):
        raise SourceError("交易狀態欄位數不符")
    return report


def parse_restrictions(payload: dict, market: str, kind: str, start: date, end: date) -> list[Notice]:
    if market not in MARKETS or kind not in KINDS or end < start or (kind == "full_delivery" and start != end):
        raise ValueError("交易狀態查詢參數不符")
    report = _table(payload, market, kind, start, end)
    titles = {
        "attention": "注意有價證券", "disposition": "處置有價證券", "full_delivery": "變更交易",
    }
    if titles[kind] not in str(report.get("title")):
        raise SourceError("交易狀態報表名稱不符")
    fields = [str(v).strip() for v in report["fields"]]
    required = ["證券代號"]
    if kind == "attention":
        required += ["日期" if market == "twse" else "公告日期", "注意交易資訊"]
    elif kind == "disposition":
        required += ["公布日期", "處置起迄時間" if market == "twse" else "處置起訖時間", "處置內容"]
    elif market == "tpex":
        required.append("變更交易")
    if any(fields.count(column) != 1 for column in required):
        raise SourceError("交易限制欄位不符")
    notices = set()
    for values in report["data"]:
        info = dict(zip(fields, values, strict=True))
        sid = str(info["證券代號"] or "").strip()
        if kind == "full_delivery":
            if market == "tpex":
                altered = str(info["變更交易"] or "").strip().upper()
                if altered not in ("Y", "Ｙ", "", "N", "Ｎ"):
                    raise SourceError("上櫃變更交易標記不明")
                if altered not in ("Y", "Ｙ"):
                    continue
            announced = first = last = start
        else:
            announced = parse_tw_date(str(info[required[1]]).replace(".", "/"))
            if not announced or announced > end or (kind == "attention" and announced < start):
                raise SourceError("交易公告日期超出查詢區間")
            if not sid and str(info[required[-1]]).strip() in {"本日無處置資料", "本日無注意資料"}:
                continue
            first = last = announced
            if kind == "disposition":
                period = re.split(r"[~～]", str(info[required[2]]))
                if len(period) != 2:
                    raise SourceError("處置公告缺少有效期間")
                first, last = map(parse_tw_date, period)
                # 處置查詢採期間交集，可能包含上月公告、本月繼續執行的證券。
                if not first or not last or max(first, announced, start) > min(last, end):
                    raise SourceError("處置期間未涵蓋查詢日期")
        if not sid:
            raise SourceError("交易限制缺少證券代號")
        if re.fullmatch(r"[1-9][0-9]{3}", sid):
            notices.add(Notice(sid, announced, first, last))
    return sorted(notices)


def fetch_restrictions(exchange, market: str, kind: str, start: date, end: date) -> list[Notice]:
    url, params = request_args(exchange.settings, market, kind, start, end)
    return parse_restrictions(exchange.http.get_json(url, params), market, kind, start, end)
