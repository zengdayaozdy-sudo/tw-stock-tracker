"""大戶持股每週更新與歷史缺口檢查。來源為集保結算所，歸檔由 wirelessr 提供。"""

from __future__ import annotations

import csv
from collections import defaultdict
from datetime import date

from engine.sources.common import SourceError
from engine.sources.tdcc import archive_distribution, parse_distribution


def _missing_weeks(repo, start, through):
    # 依加權指數日曆判斷每週末日，遇假日不一定是週五。只補追蹤範圍內有行情的日期。
    ids = sorted(set(repo.watchlist()) | set(repo.holding_ids()))
    gaps, observed = defaultdict(set), defaultdict(dict)
    if ids and start < through:
        days = repo.conn.execute(
            "WITH weeks AS (SELECT max(date) AS date FROM market_series WHERE series='taiex' "
            "AND date BETWEEN %s AND %s GROUP BY date_trunc('week', date)) "
            "SELECT p.stock_id,p.date,c.major_holder_pct FROM weeks JOIN daily_prices p USING(date) "
            "JOIN stocks s USING(stock_id) LEFT JOIN chips c USING(stock_id,date) "
            # 週檔已發布但行情同步落後時，當週前一日不能被當成另一週的週末。
            "WHERE p.stock_id=ANY(%s) AND p.date<date_trunc('week',%s::date)::date AND p.close>0 "
            "AND (s.listed_date IS NULL OR p.date>=s.listed_date) AND (s.delisted_date IS NULL OR p.date<s.delisted_date)",
            (start, through, ids, through))
        for sid, d, value in days:
            if value is None:
                gaps[d].add(sid)
            else:
                observed[d][sid] = float(value)
    return gaps, observed


def _ratio_map(rows):
    return {r["stock_id"]: r["major_holder_pct"] for r in rows}


def fill_holder_history(repo, exchange, official, *, limit: int | None) -> dict:
    """先逐檔核對同週官方大戶比例，再補舊週。歸檔失敗不影響當週官方資料。"""
    start = date.fromisoformat(exchange.settings.sources["tdcc"]["archive_start"])
    day = official[0]["date"]
    gaps, observed = _missing_weeks(repo, start, day)
    pending = len(gaps)
    warnings, n = [], 0
    if gaps and limit != 0:
        try:
            if _ratio_map(archive_distribution(exchange, day)) != _ratio_map(official):
                raise SourceError("集保歷史歸檔和當期官方數據不符")
        except (SourceError, UnicodeError, csv.Error) as exc:
            return {"history_rows": 0, "pending_weeks": pending, "warnings": [f"集保歷史歸檔待驗證 {exc}"]}
        for d in sorted(gaps, reverse=True)[:limit]:
            try:
                rows = archive_distribution(exchange, d)
                by_id = _ratio_map(rows)
                if any(by_id.get(sid) != value for sid, value in observed[d].items()):
                    raise SourceError("集保歷史歸檔與原有紀錄不一致")
            except (SourceError, UnicodeError, csv.Error) as exc:
                warnings.append(f"{d} 集保歷史資料略過 {exc}")
                if len(warnings) >= 3:
                    break
                continue
            patch = [r for r in rows if r["stock_id"] in gaps[d]]
            n += repo.upsert_chips(patch, missing_only=True)
            if len(patch) == len(gaps[d]):
                pending -= 1
            else:
                warnings.append(f"{d} 集保歷史仍有 {len(gaps[d]) - len(patch)} 檔未公布")
    return {"history_rows": n, "pending_weeks": pending, "warnings": warnings[:5]}


def update_holders(repo, exchange, today: date, *, history=False):
    cfg = exchange.settings.sources["tdcc"]
    official = parse_distribution(exchange.http.get_text(cfg["holding_distribution"]), cfg["major_holder_min_level"])
    day = official[0]["date"]
    if day > today:
        raise SourceError("集保股權分散表日期在未來")
    known = repo.known_stock_ids()
    rows = [r for r in official if r["stock_id"] in known]
    if not rows:
        raise SourceError("本週集保資料沒有可對應的股票代號")
    count = repo.upsert_chips(rows)
    history_stats = fill_holder_history(repo, exchange, official, limit=None if history else cfg["weeks_per_run"])
    return {"rows": count, "date": day.isoformat(), **history_stats}
