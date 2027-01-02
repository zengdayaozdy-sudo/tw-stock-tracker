"""各交易日共用交易所公告。確認報表期間後逐日保存，完全缺件與確定沒有受限股票分開處理。"""

from __future__ import annotations

import re
import time
from collections import defaultdict
from datetime import date, datetime, timedelta

from engine.config import TZ
from engine.sources.common import SourceError
from engine.sources.restrictions import KINDS, MARKETS, Notice

SOURCES = {(m, k) for m in MARKETS for k in KINDS}
ERRORS = (SourceError, ValueError, TypeError, KeyError, IndexError, AttributeError)
Snapshot = dict[tuple[date, str, str], list[str]]


def expand(notices: list[Notice], market: str, kind: str, days: list[date]) -> Snapshot:
    return {(day, market, kind): sorted({n.stock_id for n in notices
                                        if max(n.announced, n.start) <= day <= n.end})
            for day in days}


def store(repo, data: Snapshot, excluded=KINDS) -> int:
    if not data:
        return 0
    with repo.conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO trading_status_history(date,market,kind,stock_ids,blocks_entry) VALUES (%s,%s,%s,%s,%s) "
            "ON CONFLICT (date,market,kind) DO UPDATE SET stock_ids=excluded.stock_ids,blocks_entry=excluded.blocks_entry "
            "WHERE trading_status_history.stock_ids IS DISTINCT FROM excluded.stock_ids "
            "OR trading_status_history.blocks_entry IS DISTINCT FROM excluded.blocks_entry",
            [(d, m, k, ids, k in excluded) for (d, m, k), ids in sorted(data.items())])
        return cur.rowcount


def load(conn, start: date, end: date) -> Snapshot:
    with conn.cursor() as cur:
        cur.execute("SELECT date,market,kind,stock_ids FROM trading_status_history "
                    "WHERE date BETWEEN %s AND %s ORDER BY date,market,kind", (start, end))
        return {(d, m, k): ids for d, m, k, ids in cur}


def day_flags(data: Snapshot, day: date) -> dict[str, set[str]]:
    flags = defaultdict(set)
    for market, kind in SOURCES:
        for sid in data.get((day, market, kind), ()):
            flags[sid].add(kind)
    return dict(flags)


def _query(exchange, market, kind, days):
    # 注意、處置以整段期間查詢，涵蓋跨月仍在處置的股票。月初查詢也要有足夠資料驗證表頭。
    start = end = max(days)
    if kind != "full_delivery":
        start = min(min(days), end - timedelta(days=27))
    return expand(exchange.restrictions(market, kind, start, end), market, kind, days)


def _requests(needed):
    grouped = defaultdict(list)
    for d, m, k in needed:
        group = d if k == "full_delivery" else d.replace(day=1)
        grouped[group, k, m].append(d)
    for (_, kind, market), days in sorted(grouped.items(), reverse=True):
        yield market, kind, sorted(days)


def _collect(exchange, needed, warnings, *, deadline=None, limit=None, save=None):
    reports: Snapshot = {}
    blocked = set()
    errors = defaultdict(int)
    requests = 0
    for market, kind, days in _requests(needed):
        if (deadline and time.monotonic() >= deadline) or (limit is not None and requests >= limit):
            break
        if market in blocked:
            continue
        requests += 1
        try:
            rows = _query(exchange, market, kind, days)
        except ERRORS as exc:
            warnings.append(f"{market} {days[-1]} {kind} 交易狀態無法核對 {exc}")
            errors[market] += 1
            if errors[market] >= 3 or re.search(r"\b(?:401|403|429)\b|驗證碼|拒絕|太過頻繁", str(exc)):
                blocked.add(market)
            continue
        errors[market] = 0
        reports.update(rows)
        if save:
            save(rows)
    return reports, requests, blocked


def sync(repo, exchange, day: date, warnings: list[str], *, excluded=KINDS) -> dict[str, int]:
    """有指定日期的資料才寫入歷史。當天以 OpenAPI 補失敗來源，不覆蓋其他市場。"""
    needed = {(day, m, k) for m, k in SOURCES}
    reports, requests, blocked = _collect(exchange, needed, warnings)
    stored = store(repo, reports, excluded)
    counts = {"status_reports": len(reports), "status_saved": stored, "status_requests": requests}
    # 補跑過去日期不可清除目前的風險標記。
    if repo.conn.execute("SELECT 1 FROM daily_prices WHERE date > %s LIMIT 1", (day,)).fetchone():
        return counts
    if len(reports) < len(SOURCES):
        reports = load(repo.conn, day, day)
    flags = day_flags(reports, day)
    confirmed = {(m, k) for _, m, k in reports}
    fallback = {(m, k) for m, k in SOURCES - confirmed if m not in blocked}
    if fallback and day == datetime.now(TZ).date():
        try:
            latest = exchange.status_flags(day, only=fallback)
        except ERRORS as exc:
            warnings.append(f"交易狀態即日備援讀取失敗 {exc}")
        else:
            for sid, kinds in latest.items():
                flags.setdefault(sid, set()).update(kinds)
            confirmed.update(exchange.confirmed_status)
            warnings.extend(f"交易狀態即日備援讀取失敗 {e}" for e in exchange.last_errors)
    if confirmed != SOURCES:
        warnings.append(f"保留 {len(SOURCES - confirmed)} 份尚未確認的交易警示舊標記")
    repo.set_status_flags(flags, confirmed=confirmed)
    return counts


def fill(repo, exchange, start: date, end: date, warnings: list[str], *, excluded=KINDS,
         max_seconds: float, limit: int | None = None, commit_batches: bool = False) -> dict[str, int]:
    """只抓缺件，跨月處置按當日是否生效判斷。"""
    stop = time.monotonic() + max_seconds
    days = [d for d, _ in repo.series("taiex", start, end)]
    if not days:
        raise ValueError("指定期間沒有加權指數交易日")
    needed = {(d, m, k) for d in days for m, k in SOURCES} - load(repo.conn, start, end).keys()
    if commit_batches:
        repo.conn.commit()

    def save(rows):
        store(repo, rows, excluded)
        if commit_batches:
            repo.conn.commit()

    reports, requests, _ = _collect(exchange, needed, warnings, deadline=stop, limit=limit, save=save)
    return {"status_reports": len(reports), "status_requests": requests, "status_pending": len(needed) - len(reports)}
