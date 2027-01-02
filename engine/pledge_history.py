"""按公開資訊觀測站的月報出表日保存董監質押，保留每個市場原本的時序。"""

from __future__ import annotations

import re
from datetime import date, timedelta

from engine.repository import Repository
from engine.sources.common import SourceError
from engine.sources.pledges import MARKETS


def previous(month: date) -> date:
    return (month.replace(day=1) - timedelta(days=1)).replace(day=1)


def save_month(repo: Repository, market: str, month: date, issued: date, ratios: dict[str, float]) -> tuple[int, int]:
    """只新增股票主檔中已知的公司。即使先補新月再補舊月，股票主檔日期也不會倒退。"""
    if not ratios:
        return 0, 0
    with repo.conn.cursor() as cur:
        cur.execute(
            """WITH saved AS (
                INSERT INTO pledge_history (stock_id, period, market, published_date, ratio)
                SELECT s.stock_id, %s, %s, %s, x.ratio
                FROM unnest(%s::text[], %s::numeric[]) x(stock_id,ratio) JOIN stocks s USING(stock_id)
                ON CONFLICT DO NOTHING RETURNING stock_id, published_date, ratio
            ), updated AS (
                UPDATE stocks s SET pledge_ratio=h.ratio, pledge_date=h.published_date FROM saved h
                WHERE h.stock_id=s.stock_id AND (s.pledge_date IS NULL OR s.pledge_date<h.published_date
                    OR (s.pledge_date=h.published_date AND s.pledge_ratio IS NULL))
                RETURNING s.stock_id
            )
            SELECT (SELECT count(*) FROM saved), (SELECT count(*) FROM updated)""",
            (month, market, issued, list(ratios), list(ratios.values())))
        return cur.fetchone()


def fill(repo: Repository, exchange, as_of: date, warnings: list[str], *,
         start: date | None = None, ids: list[str] | None = None) -> dict[str, int]:
    """平日檢查最近兩期。手動回補時由近至遠，按市場逐份提交，不提早使用尚未出表的月份。"""
    current = previous(as_of)
    lower = previous(previous(start)) if start else previous(current)
    stats = {"pledge_history": 0, "pledge_updated": 0, "pledge_requests": 0}
    if ids == [] or lower > current:
        return stats
    wanted = set(ids) if ids is not None else None
    saved = set()
    # 手動指定股票可重新對帳，即使其他公司已經補過相同月份。
    if start is None:
        with repo.conn.cursor() as cur:
            cur.execute(
                "SELECT period, market FROM pledge_history WHERE period BETWEEN %s AND %s AND published_date<=%s "
                "GROUP BY period, market HAVING count(*)>=300", (lower, current, as_of))
            saved = set(cur.fetchall())
    if start:
        repo.conn.commit()
    errors = 0
    month = current
    while month >= lower:
        for market in MARKETS:
            if (month, market) in saved or (month == current and as_of.day < 12):
                continue
            stats["pledge_requests"] += 1
            try:
                ratios, issued = exchange.pledge_month(market, month)
            except (SourceError, ValueError, KeyError, TypeError) as exc:
                # 兩所出表日期不同。出表前的 404 屬於正常等待，不可拿另一市場的資料補值。
                if month == current and as_of.day < 26 and re.search(r"\b404\b", str(exc)):
                    continue
                warnings.append(f"{market} {month:%Y-%m} 董監質押月報暫缺 {exc}")
                errors += 1
                if errors >= 3 or re.search(r"\b(?:401|403|429)\b|驗證碼|拒絕|太過頻繁", str(exc)):
                    return stats
                continue
            errors = 0
            if issued > as_of:
                continue
            if wanted is not None:
                ratios = {k: v for k, v in ratios.items() if k in wanted}
            added, updated = save_month(repo, market, month, issued, ratios)
            stats["pledge_history"] += added
            stats["pledge_updated"] += updated
            if start:
                repo.conn.commit()
        month = previous(month)
    return stats
