"""自選股歷史回補與全市場篩選共用的交易所日報。

每個市場、交易日和資料集只下載一次。進度與資料一併提交，重跑不覆蓋既有觀測。
"""

from __future__ import annotations

import logging
import time
from calendar import monthrange
from collections import defaultdict
from datetime import date, timedelta

from engine.pipeline import DATA_ERRORS, fill_month, missing_financials, valid_history_patch
from engine.sources import archive, bulk_statements, statements

log = logging.getLogger(__name__)
AUTO_KEY = "public_history_auto"
MANUAL_KEY = "public_history_manual"
COMPLETED_KEY = "public_history_completed"


def pending_stocks(repo, ids: list[str], need: int, limit: int) -> list[str]:
    state = repo.setting(AUTO_KEY) or {}
    active = [s for s in state.get("ids", []) if s in ids]
    if active:
        return active[:limit]
    # 全市場每日行情可能已累積一年，剛加入的自選股仍缺少歷史月營收或季報。
    # 新上市或依法無須申報的公司若已完整掃過一次，避免每天重查同一段歷史。
    completed = repo.setting(COMPLETED_KEY) or {}
    recent = [s for s in ids if s in completed and date.fromisoformat(completed[s]) >= date.today() - timedelta(days=30)]
    with repo.conn.cursor() as cur:
        cur.execute(
            "WITH history AS (SELECT s.stock_id,s.listed_date,min(p.date) first_day,max(p.date) last_day,count(p.date) n "
            "FROM stocks s LEFT JOIN daily_prices p ON s.stock_id=p.stock_id AND p.close>0 "
            "AND (s.listed_date IS NULL OR p.date>=s.listed_date) "
            "AND (s.delisted_date IS NULL OR p.date<s.delisted_date) "
            "WHERE s.stock_id=ANY(%s) AND NOT (s.stock_id=ANY(%s)) GROUP BY s.stock_id,s.listed_date) "
            "SELECT h.stock_id FROM history h WHERE (n < %s AND (first_day IS NULL OR listed_date IS NULL "
            "OR first_day > listed_date + 7)) OR (last_day-first_day >= 240 AND 2 > "
            "(SELECT count(DISTINCT period_type) FROM financials WHERE stock_id=h.stock_id "
            "AND period_type IN ('month','quarter') AND published_date <= last_day-180)) "
            "ORDER BY n, h.stock_id LIMIT %s", (ids, recent, need, limit))
        return [r[0] for r in cur.fetchall()]


def _months(start, end):
    month = end.replace(day=1)
    while month >= start.replace(day=1):
        yield month
        month = (month - timedelta(days=1)).replace(day=1)


def _calendar(repo, exchange, start, end):
    """新資料庫先補指數月檔，避免把週末或颱風假送去查詢。"""
    days = {d for d, _ in repo.series("taiex", start.replace(day=1), end)}
    have = {d.replace(day=1) for d in days}
    for month in _months(start, end):
        if month not in have:
            rows = [r for r in exchange.taiex_month(month) if r["date"] <= end]
            repo.upsert("market_series", rows, missing_only=True)
            days.update(r["date"] for r in rows if r["series"] == "taiex")
            repo.conn.commit()
    if not days:
        raise RuntimeError("無加權指數交易日，暫停歷史回補")
    return sorted((d for d in days if start <= d <= end), reverse=True)


def _jobs(markets, start, end, days):
    """先讓評分需要的近期資料可用，再補較久的歷史。"""
    months = list(_months(start, end))
    boards = sorted(set(markets.values()))

    def financial_jobs(items):
        for m in items:
            last = m.replace(day=monthrange(m.year, m.month)[1])
            if statements.revenue_published_date(m.year, m.month) <= end:
                yield ("month", "", m, last)
            if m.month % 3 == 0 and statements.quarter_published_date(m) <= end:
                yield ("quarter", "", m, last)

    def daily_jobs(items, keys):
        for d in items:
            for key in keys:
                for board in boards:
                    yield (key, board, d, d)

    yield from financial_jobs(months[:14])
    yield from daily_jobs(days[:22], archive.TWSE_KEYS)
    yield from daily_jobs(days[22:260], ["prices"])
    for board in boards:
        for kind in ("dividend", "split", "capital_reduction"):
            for a, b in archive.action_ranges(board, kind, start, end):
                yield (kind, board, a, b)
    yield from financial_jobs(months[14:])
    yield from daily_jobs(days[22:260], [key for key in archive.TWSE_KEYS if key != "prices"])
    yield from daily_jobs(days[260:], archive.TWSE_KEYS)


def _coverage(repo, ids, start, end):
    result = defaultdict(set)
    partial = {}
    # 只有部分填入的資料列需要帶回原值核對，不傳回五年完整行情。虧損公司可無本益比。
    with repo.conn.cursor() as cur:
        cur.execute(
            "SELECT stock_id,date,"
            "CASE WHEN p.close>0 AND p.open IS NOT NULL AND p.high IS NOT NULL AND p.low IS NOT NULL "
            "AND p.volume IS NOT NULL AND p.turnover IS NOT NULL THEN NULL ELSE COALESCE(to_jsonb(p),'{}'::jsonb) END,"
            "CASE WHEN v.pb IS NOT NULL AND v.dividend_yield IS NOT NULL THEN NULL "
            "ELSE COALESCE(to_jsonb(v),'{}'::jsonb) END,"
            "c.foreign_net IS NOT NULL AND c.trust_net IS NOT NULL AND c.dealer_net IS NOT NULL,"
            "c.margin_balance IS NOT NULL AND c.short_balance IS NOT NULL,c.sbl_balance IS NOT NULL,"
            "c.foreign_holding_pct IS NOT NULL "
            "FROM (SELECT * FROM daily_prices WHERE stock_id=ANY(%s) AND date BETWEEN %s AND %s) p "
            "FULL JOIN (SELECT * FROM valuations WHERE stock_id=ANY(%s) AND date BETWEEN %s AND %s) v "
            "USING(stock_id,date) LEFT JOIN chips c USING(stock_id,date)",
            (ids, start, end, ids, start, end))
        for sid, day, price, valuation, inst, margin, sbl, holding in cur:
            for key, existing in (("prices", price), ("valuations", valuation)):
                if existing is None:
                    result[key, day].add(sid)
                elif existing:
                    partial[key, sid, day] = existing
            for key, ok in (("institutional", inst), ("margin", margin), ("sbl", sbl), ("shareholding", holding)):
                if ok:
                    result[key, day].add(sid)
    return result, partial


def backfill(repo, exchange, ids: list[str], years: int, today: date, *, auto=False, max_seconds=19_200) -> dict:
    if years <= 0:
        raise ValueError("回補年數必須大於零")
    ids = sorted(set(ids))
    if not ids:
        return {"pending": 0}
    markets = repo.stock_markets(ids)
    if set(ids) != markets.keys() or not set(markets.values()) <= {"twse", "tpex"}:
        raise ValueError("回補標的缺少上市櫃市場資料，請先更新股票清單")
    listed = dict.fromkeys(ids, date.min) | repo.listing_dates(ids)
    deadline = time.monotonic() + max_seconds
    key = AUTO_KEY if auto else MANUAL_KEY
    state = repo.setting(key) or {}
    if state.get("ids") != ids or state.get("years") != years:
        state = {"ids": ids, "years": years, "end": today.isoformat(), "cursor": 0, "retry": []}
    end = date.fromisoformat(state["end"])
    start = max(min(listed.values()), end.replace(year=end.year - years, day=1))
    days = _calendar(repo, exchange, start, end)
    # 日曆補齊、上市日或市場更正會改變工作順序，不沿用舊索引。
    layout = {"days": [d.isoformat() for d in days], "start": start.isoformat(), "markets": markets}
    if state.get("layout") != layout:
        state.update(layout=layout, cursor=0, retry=[])
    jobs = list(_jobs(markets, start, end, days))
    coverage, partial = _coverage(repo, ids, start, end)
    counts, warnings, report_cache = defaultdict(int), [], {}
    retry = list(state["retry"])
    # 先做新工作再重試，避免同一批晚公告的報表阻擋後面所有行情。
    work = [*range(state["cursor"], len(jobs)), *retry]
    consecutive_failures = 0

    def save():
        pending = state["cursor"] < len(jobs) or state["retry"]
        repo.set_setting(key, state if pending else {})
        if auto and not pending:
            completed = repo.setting(COMPLETED_KEY) or {}
            completed.update({sid: today.isoformat() for sid in ids})
            repo.set_setting(COMPLETED_KEY, completed)
        repo.conn.commit()

    def process(job):
        kind, market, a, b = job
        candidates = {sid for sid, board in markets.items() if (not market or board == market) and listed[sid] <= b}
        if kind == "month":
            valid = {sid: m for sid, m in markets.items() if sid in candidates}
            counts["financials"] += fill_month(repo, exchange, valid, a, end, warnings)
        elif kind == "quarter":
            period = f"{a.year}Q{a.month//3}"
            missing = missing_financials(repo, list(candidates), "quarter", period)
            bulk = bulk_statements.bulk_quarters(exchange, sorted(missing), period, report_cache, warnings)
            if bulk:
                counts["financials"] += repo.upsert("financials", bulk, missing_only=True)
                repo.conn.commit()
            for sid in sorted(missing - {row["stock_id"] for row in bulk}):
                if time.monotonic() >= deadline:
                    return False
                try:
                    row = statements.fetch_quarter(exchange, sid, period, report_cache)
                except statements.StatementUnavailable as exc:
                    # 舊期別若當年沒有同口徑申報，保留空值。不可永遠佔住自動回補清單。
                    if (today - statements.quarter_published_date(b)).days > 180:
                        warnings.append(f"{exc}，保留原值或空白")
                    else:
                        warnings.append(f"{sid} {period} 季報讀取失敗 {exc}")
                    continue
                except DATA_ERRORS as exc:
                    warnings.append(f"{sid} {period} 季報讀取失敗 {exc}")
                    continue
                counts["financials"] += repo.upsert("financials", [row], missing_only=True)
                repo.conn.commit()
        elif kind in archive.TWSE_KEYS:
            wanted = candidates - coverage[kind, a]
            if not wanted:
                return True
            rows = [r for r in archive.daily_archive(exchange, market, kind, a)
                    if r["stock_id"] in wanted and r["date"] == a]
            if kind in ("prices", "valuations"):
                rows = [r for r in rows if valid_history_patch(
                    r, partial.get((kind, r["stock_id"], a), {}), market, kind, warnings)]
                table = "daily_prices" if kind == "prices" else "valuations"
                counts[kind] += repo.upsert(table, rows, missing_only=True)
            else:
                counts[kind] += repo.upsert_chips(rows, missing_only=True)
        elif candidates:
            rows = archive.actions(exchange, market, kind, a, b, candidates)
            counts["adjustments"] += repo.upsert("price_adjustments", rows, missing_only=True)
        return True

    for i, idx in enumerate(work):
        if time.monotonic() >= deadline:
            break
        n = len(warnings)
        try:
            if not process(jobs[idx]):
                break
        except DATA_ERRORS as exc:
            warnings.append(f"{jobs[idx][0]} {jobs[idx][2]} 讀取失敗 {exc}")
        failed = any("讀取失敗" in w for w in warnings[n:])
        if idx in retry:
            state["retry"].remove(idx)
            if failed:
                state["retry"].append(idx)
        else:
            state["cursor"] = idx + 1
            if failed:
                state["retry"].append(idx)
        consecutive_failures = consecutive_failures + 1 if failed else 0
        if consecutive_failures >= 4:
            break
        if i % 25 == 0:
            save()
    save()
    pending = len(jobs) - state["cursor"] + len(state["retry"])
    if warnings:
        log.warning("本次歷史回補有 %d 項提示，詳見系統狀態的回補紀錄", len(warnings))
    return {**counts, "pending": pending, "warning_count": len(warnings), "warnings": warnings[:10]}


def screen_prices(repo, exchange, ids, start, end, log, *, need=240):
    """候選股先用本機已存收盤價，缺的交易日依市場共用一份官方日報。"""
    if not ids:
        return {}, []
    markets = repo.stock_markets(ids)
    listed = repo.listing_dates(ids)
    values, errors = defaultdict(dict), []
    for sid, d, close in repo.closes(ids, start, end):
        if close > 0:
            values[sid][d] = close
    days = [d for d, _ in repo.series("taiex", start, end)]
    if len(days) < need:
        days = sorted(_calendar(repo, exchange, start, end))
    active = {board: {s for s, b in markets.items() if b == board} for board in sorted(set(markets.values()))}
    observed = defaultdict(int)
    failed = set()
    for i, day in enumerate(reversed(days), 1):
        for board, pending in active.items():
            pending.difference_update({s for s in pending if day < listed.get(s, date.min)})
            missing = {s for s in pending if day not in values[s]}
            if missing:
                try:
                    for r in archive.daily_archive(exchange, board, "prices", day):
                        if r["stock_id"] in missing:
                            values[r["stock_id"]][day] = r["close"]
                except DATA_ERRORS as exc:
                    # 明確的請求失敗不能被更舊的收盤價補位，否則年線及相對強度會錯位。
                    errors.append(f"{board} {day} {exc}")
                    failed.update(missing)
                    pending.difference_update(missing)
            for sid in list(pending):
                if day in values[sid]:
                    observed[sid] += 1
                    if observed[sid] >= need:
                        pending.remove(sid)
        if not any(active.values()):
            break
        if i % 50 == 0:
            log(f"  股價 {i}/{len(days)} 個交易日")
    return {s: prices for s, prices in values.items() if s not in failed}, errors
