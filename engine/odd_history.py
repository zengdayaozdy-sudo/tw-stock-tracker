"""按交易日、交易所共用一份盤中零股報表。只補一般行情存在的標的。"""

from __future__ import annotations

import re
import time
from collections import defaultdict
from datetime import date

from engine.repository import Repository
from engine.sources.common import SourceError

FIRST_DAY = date(2020, 10, 26)
_COLS = ("stock_id", "date", "open", "high", "low", "close", "volume", "trades", "turnover")


def gaps(repo: Repository, ids: list[str], start: date, end: date) -> dict:
    missing = defaultdict(set)
    if not ids or end < max(start, FIRST_DAY):
        return missing
    with repo.conn.cursor() as cur:
        cur.execute(
            "SELECT p.date, s.market, p.stock_id FROM daily_prices p JOIN stocks s USING(stock_id) "
            "LEFT JOIN odd_lot_prices o USING(stock_id,date) "
            "WHERE p.stock_id = ANY(%s) AND p.date BETWEEN %s AND %s AND p.close > 0 AND o.stock_id IS NULL "
            "AND (s.listed_date IS NULL OR p.date >= s.listed_date) "
            "AND (s.delisted_date IS NULL OR p.date < s.delisted_date)",
            (ids, max(start, FIRST_DAY), end))
        for day, market, sid in cur:
            missing[day, market].add(sid)
    return missing


def insert_missing(repo: Repository, rows: list[dict]) -> int:
    if not rows:
        return 0
    # 零量的空價格也屬於完整紀錄，不可把兩份報表的價格與量拼在一起。
    with repo.conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO odd_lot_prices (stock_id,date,open,high,low,close,volume,trades,turnover) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (stock_id,date) DO NOTHING",
            [tuple(row[col] for col in _COLS) for row in rows])
        return cur.rowcount


def fill(repo: Repository, exchange, ids: list[str], start: date, end: date, warnings: list[str], *,
         limit: int | None = None, commit_batches: bool = False, max_seconds: float | None = None) -> dict:
    """收盤更新有查詢上限。手動回補逐表存檔，連續失敗或遇到限流即暫停該市場。"""
    stop = time.monotonic() + max_seconds if max_seconds is not None else None
    missing = gaps(repo, ids, start, end)
    if commit_batches:
        repo.conn.commit()
    blocked = set()
    failed = defaultdict(int)
    requests = saved = handled = 0
    for (day, market), wanted in sorted(missing.items(), reverse=True):
        if (limit is not None and requests >= limit) or (stop is not None and time.monotonic() >= stop):
            break
        if market in blocked:
            continue
        requests += 1
        try:
            rows = exchange.odd_lots(market, day)
            batch = [r for r in rows if r["date"] == day and r["stock_id"] in wanted]
            if not batch:
                raise SourceError("找不到對應交易日的標的")
        except (SourceError, ValueError, KeyError, TypeError, IndexError) as exc:
            warnings.append(f"{market} {day} 盤中零股資料暫缺 {exc}")
            failed[market] += 1
            if failed[market] >= 3 or re.search(r"\b(?:401|403|429)\b|驗證碼|拒絕|太過頻繁", str(exc)):
                blocked.add(market)
            continue
        failed[market] = 0
        saved += insert_missing(repo, batch)
        handled += len({r["stock_id"] for r in batch})
        if commit_batches:
            repo.conn.commit()
    return {"odd_lots": saved, "odd_lot_requests": requests,
            "odd_lot_pending": sum(map(len, missing.values())) - handled}
