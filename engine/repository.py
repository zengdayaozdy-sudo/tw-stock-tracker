"""資料庫讀寫。所有寫入皆為 upsert，可重複執行（補跑同一天不會重複）。"""

from __future__ import annotations

import json
from collections.abc import Iterable
from datetime import date, datetime
from typing import Any

# 舊行情可能混入興櫃成交。上市櫃模型的均線、量能、籌碼與估值應採相同交易期間。
LISTED_HISTORY_SQL = (
    "JOIN stocks USING (stock_id) WHERE stock_id = ANY(%s) AND date BETWEEN %s AND %s "
    "AND (listed_date IS NULL OR date >= listed_date) AND (delisted_date IS NULL OR date < delisted_date)"
)

UPSERT_SPECS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    # 資料表: (主鍵欄位, 其他欄位)
    "daily_prices": (("stock_id", "date"), ("open", "high", "low", "close", "volume", "turnover")),
    "valuations": (("stock_id", "date"), ("pe", "pb", "dividend_yield")),
    "financials": (("stock_id", "period_type", "period"), ("published_date", "metrics")),
    "scores": (("stock_id", "date", "horizon"), ("total", "fundamental", "technical", "chips", "breakdown", "status")),
    "market_series": (("series", "date"), ("value",)),
    "market": (("date",), ("light", "inputs", "group_strength", "rebound")),
    "events": (("stock_id", "date", "event_type"), ("note", "source")),
    "price_adjustments": (("stock_id", "date", "kind"), ("before_price", "after_price")),
}

# chips 由多個來源分批寫入，只更新本次有提供的欄位
CHIP_COLUMNS = (
    "foreign_net", "trust_net", "dealer_net", "foreign_holding_pct",
    "margin_balance", "short_balance", "major_holder_pct", "branches", "sbl_balance",
)

# 歷史季報同一科目可能沿用不同欄名。補資料時不可用優先讀取的新欄名遮蓋舊值。
_FINANCIAL_ALIASES = {
    "IncomeAfterTaxes": ("IncomeAfterTax",),
    "ContractLiabilitiesCurrent": ("CurrentContractLiabilities", "ContractLiabilities"),
    "Revenue": ("OperatingRevenue",),
    "CostOfGoodsSold": ("OperatingCosts",),
    "Equity": ("TotalEquity",),
    "Liabilities": ("TotalLiabilities",),
}


def _financial_patch() -> str:
    # 欄名只取自上述固定清單。SQL 在衝突時檢查當下資料，數值 0 也要保留。
    keep = []
    for key, aliases in _FINANCIAL_ALIASES.items():
        present = " OR ".join(f"financials.metrics->>'{alias}' IS NOT NULL" for alias in aliases)
        keep.append(f"CASE WHEN {present} THEN '{key}' END")
    protected = f"array_remove(ARRAY[{', '.join(keep)}], NULL)"
    return (f"metrics = (EXCLUDED.metrics - {protected}) || jsonb_strip_nulls(financials.metrics), "
            "published_date = GREATEST(financials.published_date, EXCLUDED.published_date)")


def _adapt(value: Any) -> Any:
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return value


class Repository:
    def __init__(self, conn):
        self.conn = conn

    def upsert(self, table: str, rows: Iterable[dict], *, missing_only: bool = False) -> int:
        keys, cols = UPSERT_SPECS[table]
        rows = list(rows)
        if not rows:
            return 0
        all_cols = keys + cols
        updates = ", ".join(f"{c} = EXCLUDED.{c}" for c in cols)
        if missing_only:
            updates = ", ".join(f"{c} = COALESCE({table}.{c}, EXCLUDED.{c})" for c in cols)
            if table == "financials":
                # 同一季可能已有損益表但缺少資產負債表，永不覆蓋已有數值，也不提前可用日。
                updates = _financial_patch()
        sql = (
            f"INSERT INTO {table} ({', '.join(all_cols)}) VALUES ({', '.join(['%s'] * len(all_cols))}) "
            f"ON CONFLICT ({', '.join(keys)}) DO UPDATE SET "
            + updates
        )
        if table == "events":
            sql += " WHERE events.source <> 'manual' OR EXCLUDED.source = 'manual'"
        with self.conn.cursor() as cur:
            cur.executemany(sql, [tuple(_adapt(r.get(c)) for c in all_cols) for r in rows])
            if table == "events":
                return cur.rowcount
        return len(rows)

    def upsert_chips(self, rows: Iterable[dict], *, missing_only: bool = False) -> int:
        # 依欄位組合分批，用 executemany 一次送出（逐筆送出跨洲連線會非常慢）
        batches: dict[tuple[str, ...], list[tuple]] = {}
        for r in rows:
            cols = tuple(c for c in CHIP_COLUMNS if r.get(c) is not None)
            if cols:
                batches.setdefault(cols, []).append((r["stock_id"], r["date"], *(_adapt(r[c]) for c in cols)))
        with self.conn.cursor() as cur:
            for cols, values in batches.items():
                cur.executemany(
                    f"INSERT INTO chips (stock_id, date, {', '.join(cols)}) "
                    f"VALUES ({', '.join(['%s'] * (len(cols) + 2))}) "
                    f"ON CONFLICT (stock_id, date) DO UPDATE SET "
                    + ", ".join(f"{c} = COALESCE(chips.{c}, EXCLUDED.{c})" if missing_only
                                else f"{c} = EXCLUDED.{c}" for c in cols),
                    values,
                )
        return sum(len(v) for v in batches.values())

    def upsert_stocks(self, rows: Iterable[dict]) -> int:
        rows = list(rows)
        with self.conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO stocks (stock_id, name, market, industry, listed_date, shares) "
                "VALUES (%s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (stock_id) DO UPDATE SET name = EXCLUDED.name, market = EXCLUDED.market, "
                "industry = COALESCE(EXCLUDED.industry, stocks.industry), "
                "listed_date = COALESCE(EXCLUDED.listed_date, stocks.listed_date), "
                "shares = COALESCE(EXCLUDED.shares, stocks.shares), updated_at = now()",
                [
                    (r["stock_id"], r["name"], r["market"], r.get("industry"), r.get("listed_date"), r.get("shares"))
                    for r in rows
                ],
            )
        return len(rows)

    def update_market_caps(self, trade_date: date) -> int:
        """市值 = 發行股數 × 當日收盤價。"""
        with self.conn.cursor() as cur:
            cur.execute(
                "UPDATE stocks s SET market_cap = s.shares * p.close FROM daily_prices p "
                "WHERE p.stock_id = s.stock_id AND p.date = %s AND s.shares IS NOT NULL AND p.close IS NOT NULL",
                (trade_date,),
            )
            return cur.rowcount

    def set_status_flags(self, flags: dict[str, set[str]], *,
                         confirmed: set[tuple[str, str]] | None = None) -> None:
        """只換掉確認成功的市場與類別，避免單一來源故障時清除其他警示。"""
        changes = []
        with self.conn.cursor() as cur:
            for market in ("twse", "tpex"):
                kinds = ({"disposition", "attention", "full_delivery"} if confirmed is None
                         else {kind for m, kind in confirmed if m == market})
                if not kinds:
                    continue
                cur.execute("SELECT stock_id,status FROM stocks WHERE market=%s "
                            "AND (status && %s::text[] OR stock_id=ANY(%s)) ORDER BY stock_id FOR UPDATE",
                            (market, sorted(kinds), list(flags)))
                for sid, previous in cur:
                    updated = sorted((set(previous) - kinds) | (flags.get(sid, set()) & kinds))
                    if updated != previous:
                        changes.append((updated, sid))
            if changes:
                cur.executemany("UPDATE stocks SET status=%s WHERE stock_id=%s", changes)

    # ---------- 讀取 ----------
    def watchlist(self) -> list[str]:
        with self.conn.cursor() as cur:
            cur.execute("SELECT stock_id FROM watchlist ORDER BY stock_id")
            return [r[0] for r in cur.fetchall()]

    def all_stock_ids(self) -> list[str]:
        with self.conn.cursor() as cur:
            cur.execute("SELECT stock_id FROM stocks WHERE delisted_date IS NULL ORDER BY stock_id")
            return [r[0] for r in cur.fetchall()]

    def known_stock_ids(self) -> set[str]:
        with self.conn.cursor() as cur:
            cur.execute("SELECT stock_id FROM stocks")
            return {r[0] for r in cur.fetchall()}

    def stock_markets(self, ids: list[str]) -> dict[str, str]:
        with self.conn.cursor() as cur:
            cur.execute("SELECT stock_id, market FROM stocks WHERE stock_id = ANY(%s)", (ids,))
            return dict(cur.fetchall())

    def listing_dates(self, ids: list[str]) -> dict[str, date]:
        with self.conn.cursor() as cur:
            cur.execute("SELECT stock_id, listed_date FROM stocks WHERE stock_id=ANY(%s) AND listed_date IS NOT NULL",
                        (ids,))
            return dict(cur.fetchall())

    def latest_period(self, stock_id: str, period_type: str) -> str | None:
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT max(period) FROM financials WHERE stock_id = %s AND period_type = %s",
                (stock_id, period_type),
            )
            return cur.fetchone()[0]

    def financials_as_of(self, stock_id: str, as_of: date, period_type: str) -> list[dict]:
        """只回傳在 as_of 當天（含）以前已公布的財報，避免偷看未來。"""
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT period, published_date, metrics FROM financials "
                "WHERE stock_id = %s AND period_type = %s AND published_date <= %s ORDER BY period",
                (stock_id, period_type, as_of),
            )
            return [{"period": p, "published_date": d, "metrics": m} for p, d, m in cur.fetchall()]

    def count_rows(self, table: str, on_date: date) -> int:
        with self.conn.cursor() as cur:
            cur.execute(f"SELECT count(*) FROM {table} WHERE date = %s", (on_date,))
            return cur.fetchone()[0]

    # ---------- 濾網（第 4 階段） ----------
    def replace_flags(self, on_date: date, filter_name: str, rows: Iterable[dict]) -> int:
        """覆寫某一濾網在某日的結果（重跑同一步驟不會殘留舊資料）。"""
        rows = list(rows)
        with self.conn.cursor() as cur:
            cur.execute("DELETE FROM screen_flags WHERE date = %s AND filter = %s", (on_date, filter_name))
            cur.executemany(
                "INSERT INTO screen_flags (stock_id, date, filter, kind, reason, detail) "
                "VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
                [
                    (r["stock_id"], on_date, filter_name, r["kind"], r["reason"], _adapt(r.get("detail") or {}))
                    for r in rows
                ],
            )
        return len(rows)

    def flags(self, on_date: date) -> dict[str, list[dict]]:
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT stock_id, filter, kind, reason, detail FROM verified_screen_flags WHERE date = %s "
                "ORDER BY stock_id, filter, reason",
                (on_date,),
            )
            out: dict[str, list[dict]] = {}
            for sid, f, kind, reason, detail in cur.fetchall():
                out.setdefault(sid, []).append({"filter": f, "kind": kind, "reason": reason, "detail": detail})
            return out

    def series(self, name: str, start: date, end: date) -> list[tuple[date, float]]:
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT date, value FROM market_series WHERE series = %s AND date BETWEEN %s AND %s ORDER BY date",
                (name, start, end),
            )
            return [(d, float(v)) for d, v in cur.fetchall()]

    def latest_series_date(self, name: str) -> date | None:
        with self.conn.cursor() as cur:
            cur.execute("SELECT max(date) FROM market_series WHERE series = %s", (name,))
            return cur.fetchone()[0]

    def closes(self, ids: list[str], start: date, end: date) -> list[tuple[str, date, float]]:
        if not ids:
            return []
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT stock_id, date, close FROM daily_prices "
                + LISTED_HISTORY_SQL + " AND close IS NOT NULL ORDER BY date",
                (ids, start, end),
            )
            return [(s, d, float(c)) for s, d, c in cur.fetchall()]

    def insert_news(self, rows: Iterable[dict]) -> int:
        """新增新聞與重大訊息；已存在（同一去重鍵）者略過，不會覆寫既有判讀。"""
        rows = list(rows)
        with self.conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO news (stock_id, published_at, source, title, url, body, dedup_key, scope, topic) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
                [
                    (r["stock_id"], r["published_at"], r["source"], r["title"], r.get("url"), r.get("body"),
                     r["dedup_key"], r.get("scope") or "stock", r.get("topic"))
                    for r in rows
                ],
            )
        return len(rows)

    def existing_news_keys(self, keys: list[str]) -> set[str]:
        if not keys:
            return set()
        with self.conn.cursor() as cur:
            cur.execute("SELECT dedup_key FROM news WHERE dedup_key = ANY(%s)", (keys,))
            return {r[0] for r in cur.fetchall()}

    def unjudged_news(self, ids: list[str], since: datetime, limit: int) -> list[dict]:
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT news_id, stock_id, published_at, source, title, body, url, scope, topic FROM news "
                "WHERE (stock_id = ANY(%s) OR scope <> 'stock') AND published_at >= %s AND is_major_negative IS NULL "
                "ORDER BY (scope = 'stock') DESC, published_at DESC LIMIT %s",
                (ids, since, limit),
            )
            cols = ("news_id", "stock_id", "published_at", "source", "title", "body", "url", "scope", "topic")
            return [dict(zip(cols, r, strict=True)) for r in cur.fetchall()]

    def save_judgment(self, news_id: int, j: dict) -> None:
        with self.conn.cursor() as cur:
            cur.execute(
                "UPDATE news SET is_major_negative = %s, event_type = %s, confidence = %s, summary = %s, "
                "judged_by = %s, judged_at = now() WHERE news_id = %s",
                (j["is_major_negative"], j.get("event_type"), j.get("confidence"), j.get("summary"),
                 j.get("judged_by"), news_id),
            )

    def negative_news(self, ids: list[str], since: datetime, until: datetime) -> list[dict]:
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT news_id, stock_id, published_at, title, url, event_type, confidence, summary, judged_by, "
                "scope, topic FROM news WHERE (stock_id = ANY(%s) OR scope <> 'stock') "
                "AND published_at BETWEEN %s AND %s AND is_major_negative ORDER BY published_at",
                (ids, since, until),
            )
            cols = ("news_id", "stock_id", "published_at", "title", "url", "event_type", "confidence", "summary",
                    "judged_by", "scope", "topic")
            return [dict(zip(cols, r, strict=True)) for r in cur.fetchall()]

    def sync_conferences(self, market: str, month: date, rows: list[dict], today: date) -> tuple[int, int]:
        """只同步已核對的一個市場與月份。改期或撤回只清理此來源尚未舉行的場次。"""
        if (market not in ("twse", "tpex") or month.day != 1
                or any(r["date"].replace(day=1) != month or r["event_type"] != "法說會" for r in rows)):
            raise ValueError("法說會同步範圍不符")
        if not rows:
            return 0, 0
        source = f"mops_conference_{market}"
        with self.conn.cursor() as cur:
            cur.execute("""
                WITH announced AS (
                    SELECT f.* FROM jsonb_to_recordset(%s::jsonb) AS f(stock_id text, date date, note text)
                    JOIN stocks s ON s.stock_id=f.stock_id AND s.market=%s
                ), saved AS (
                    INSERT INTO events(stock_id, date, event_type, note, source)
                    SELECT stock_id, date, '法說會', note, %s FROM announced
                    ON CONFLICT(stock_id,date,event_type) DO UPDATE SET note=EXCLUDED.note
                    WHERE events.source=EXCLUDED.source AND events.note IS DISTINCT FROM EXCLUDED.note
                    RETURNING 1
                ), withdrawn AS (
                    DELETE FROM events e WHERE e.source=%s AND e.event_type='法說會'
                    AND e.date >= GREATEST(%s::date,%s::date) AND e.date < %s::date + interval '1 month'
                    AND EXISTS (SELECT 1 FROM announced)
                    AND NOT EXISTS (SELECT 1 FROM announced a WHERE a.stock_id=e.stock_id AND a.date=e.date)
                    RETURNING 1
                )
                SELECT (SELECT count(*) FROM saved), (SELECT count(*) FROM withdrawn)""",
                (json.dumps(rows, default=str, ensure_ascii=False), market, source, source, today, month, month))
            return cur.fetchone()

    def events_between(self, ids: list[str], start: date, end: date) -> list[dict]:
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT stock_id, date, event_type, note FROM events "
                "WHERE stock_id = ANY(%s) AND date BETWEEN %s AND %s ORDER BY date",
                (ids, start, end),
            )
            return [dict(zip(("stock_id", "date", "event_type", "note"), r, strict=True)) for r in cur.fetchall()]

    def stock_status(self, ids: list[str], as_of: date | None = None) -> dict[str, list[str]]:
        if as_of is not None:
            from engine.status_history import SOURCES, day_flags, load
            data = load(self.conn, as_of, as_of)
            if len(data) == len(SOURCES):
                flags = day_flags(data, as_of)
                return {sid: sorted(flags.get(sid, ())) for sid in ids}
        with self.conn.cursor() as cur:
            cur.execute("SELECT stock_id, status FROM stocks WHERE stock_id = ANY(%s)", (ids,))
            return {s: list(st or []) for s, st in cur.fetchall()}

    def avg_volume(self, ids: list[str], as_of: date, days: int) -> dict[str, tuple[float, int]]:
        """近 N 個交易日（含當日）平均成交股數與實際筆數。"""
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT stock_id, avg(volume), count(*) FROM ("
                " SELECT stock_id, volume, row_number() OVER (PARTITION BY stock_id ORDER BY date DESC) AS rn"
                " FROM daily_prices WHERE stock_id = ANY(%s) AND date <= %s"
                ") t WHERE rn <= %s GROUP BY stock_id",
                (ids, as_of, days),
            )
            return {s: (float(v or 0), int(n)) for s, v, n in cur.fetchall()}

    def financial_periods(self, ids: list[str], as_of: date) -> dict[tuple[str, str], str]:
        """每檔在 as_of 當天已公布的最新期別 {(stock_id, period_type): period}。"""
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT stock_id, period_type, max(period) FROM financials "
                "WHERE stock_id = ANY(%s) AND published_date <= %s GROUP BY 1, 2",
                (ids, as_of),
            )
            return {(s, t): p for s, t, p in cur.fetchall()}

    def score_totals(self, on_date: date, horizon: str) -> dict[str, float]:
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT stock_id, total FROM scores WHERE date = %s AND horizon = %s AND status <> 'insufficient_data' "
                "AND total IS NOT NULL",
                (on_date, horizon),
            )
            return {s: float(t) for s, t in cur.fetchall()}

    def mark_excluded_scores(self, on_date: date, ids: Iterable[str]) -> int:
        """依當日排除結果更新 scores.status（先還原再標記，重跑結果一致）。"""
        with self.conn.cursor() as cur:
            cur.execute("UPDATE scores SET status = 'ok' WHERE date = %s AND status = 'excluded'", (on_date,))
            cur.execute(
                "UPDATE scores SET status = 'excluded' WHERE date = %s AND stock_id = ANY(%s) AND status = 'ok'",
                (on_date, list(ids)),
            )
            return cur.rowcount

    # ---------- 訊號（第 5 階段） ----------
    def latest_job(self, job: str, run_date: date) -> tuple[str, dict] | None:
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT status, detail FROM verified_jobs WHERE job = %s AND run_date = %s "
                "ORDER BY started_at DESC, log_id DESC LIMIT 1",
                (job, run_date),
            )
            row = cur.fetchone()
            return (row[0], row[1] or {}) if row else None

    def score_rows(self, on_date: date, ids: list[str]) -> dict[tuple[str, str], dict]:
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT stock_id, horizon, total, fundamental, technical, chips, breakdown, status FROM scores "
                "WHERE date = %s AND stock_id = ANY(%s)",
                (on_date, ids),
            )
            out = {}
            for sid, h, total, f, t, c, b, status in cur.fetchall():
                out[(sid, h)] = {
                    "total": None if total is None else float(total),
                    "fundamental": None if f is None else float(f),
                    "technical": None if t is None else float(t),
                    "chips": None if c is None else float(c),
                    "breakdown": b or {},
                    "status": status,
                }
            return out

    def market_rebound(self, on_date: date) -> dict | None:
        with self.conn.cursor() as cur:
            cur.execute("SELECT rebound FROM market WHERE date = %s", (on_date,))
            row = cur.fetchone()
            return row[0] if row else None

    def price_panel(self, ids: list[str], start: date, end: date) -> list[tuple[str, date, float, float]]:
        """寬度指標用：(代號, 日期, 收盤, 成交量)，未還原除權息。"""
        if not ids:
            return []
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT stock_id, date, close, volume FROM daily_prices "
                + LISTED_HISTORY_SQL + " AND close IS NOT NULL ORDER BY date",
                (ids, start, end),
            )
            return [(s, d, float(c), float(v or 0)) for s, d, c, v in cur.fetchall()]

    def market_light(self, on_date: date) -> str | None:
        with self.conn.cursor() as cur:
            cur.execute("SELECT light FROM market WHERE date = %s", (on_date,))
            row = cur.fetchone()
            return row[0] if row else None

    def setting(self, key: str, default: Any = None) -> Any:
        with self.conn.cursor() as cur:
            cur.execute("SELECT value FROM settings WHERE key = %s", (key,))
            row = cur.fetchone()
            return row[0] if row else default

    def total_capital(self) -> float:
        """總資金＝目前持股成本合計（含手續費）。2026-11-12 擁有者決定不用預設值，以實際持股為準。

        持股全部賣出時沿用最後一次算出的金額，建議張數才不會變成 0；每次算出新值會寫回 settings 供網站顯示修改時間。
        """
        with self.conn.cursor() as cur:
            cur.execute("SELECT COALESCE(SUM(shares * avg_cost), 0) FROM holdings WHERE shares > 0")
            cost = round(float(cur.fetchone()[0] or 0))
        stored = round(float(self.setting("total_capital", 0) or 0))
        if cost > 0 and cost != stored:
            self.set_setting("total_capital", cost)
        return float(cost or stored)

    def holdings_value(self, as_of: date) -> dict[str, float]:
        """目前持股市值（股數 × as_of 當天以前最後收盤，查無收盤時用成本）。"""
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT h.stock_id, h.shares * COALESCE(("
                " SELECT close FROM daily_prices p WHERE p.stock_id = h.stock_id AND p.date <= %s"
                " AND p.close IS NOT NULL ORDER BY p.date DESC LIMIT 1), h.avg_cost) FROM holdings h",
                (as_of,),
            )
            return {s: float(v) for s, v in cur.fetchall()}

    def stock_names(self, ids: list[str]) -> dict[str, str]:
        with self.conn.cursor() as cur:
            cur.execute("SELECT stock_id, name FROM stocks WHERE stock_id = ANY(%s)", (ids,))
            return dict(cur.fetchall())

    def replace_signals(self, on_date: date, side: str, rows: Iterable[dict]) -> int:
        rows = list(rows)
        cols = ("stock_id", "date", "horizon", "side", "triggers", "entry_low", "entry_high", "stop_loss",
                "take_profit", "suggested_lots", "reason", "detail")
        with self.conn.cursor() as cur:
            cur.execute("DELETE FROM signals WHERE date = %s AND side = %s", (on_date, side))
            cur.executemany(
                f"INSERT INTO signals ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))})",
                [tuple(_adapt(r.get(c)) if c != "triggers" else r[c] for c in cols) for r in rows],
            )
        return len(rows)

    # ---------- 通知（第 6 階段） ----------
    def market_row(self, on_date: date) -> dict | None:
        with self.conn.cursor() as cur:
            cur.execute("SELECT light, inputs, group_strength, rebound FROM market WHERE date = %s", (on_date,))
            row = cur.fetchone()
            return ({"light": row[0], "inputs": row[1] or {}, "group_strength": row[2] or [], "rebound": row[3]}
                    if row else None)

    def signals_on(self, on_date: date, side: str) -> list[dict]:
        cols = ("stock_id", "horizon", "triggers", "entry_low", "entry_high", "stop_loss", "take_profit",
                "suggested_lots", "reason", "detail")
        with self.conn.cursor() as cur:
            cur.execute(
                f"SELECT {', '.join(cols)} FROM eligible_signals WHERE date = %s AND side = %s "
                "ORDER BY horizon DESC, (detail->'score'->>'total')::numeric DESC NULLS LAST, stock_id",
                (on_date, side),
            )
            out = []
            for r in cur.fetchall():
                d = dict(zip(cols, r, strict=True))
                for k in ("entry_low", "entry_high", "stop_loss", "take_profit"):
                    d[k] = None if d[k] is None else float(d[k])
                out.append(d)
            return out

    def holdings_detail(self, as_of: date) -> list[dict]:
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT h.stock_id, s.name, h.shares, h.avg_cost, h.stop_loss, h.take_profit, ("
                " SELECT close FROM daily_prices p WHERE p.stock_id = h.stock_id AND p.date <= %s"
                " AND p.close IS NOT NULL ORDER BY p.date DESC LIMIT 1) "
                "FROM holdings h JOIN stocks s USING (stock_id) ORDER BY h.stock_id",
                (as_of,),
            )
            cols = ("stock_id", "name", "shares", "avg_cost", "stop_loss", "take_profit", "close")
            out = []
            for r in cur.fetchall():
                d = dict(zip(cols, r, strict=True))
                for k in ("avg_cost", "stop_loss", "take_profit", "close"):
                    d[k] = None if d[k] is None else float(d[k])
                out.append(d)
            return out

    def jobs_on(self, run_date: date) -> list[dict]:
        """某日各步驟最新一筆執行紀錄。"""
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT DISTINCT ON (job) job, status, detail, started_at FROM job_logs "
                "WHERE run_date = %s ORDER BY job, started_at DESC, log_id DESC",
                (run_date,),
            )
            return [{"job": j, "status": s, "detail": d or {}, "started_at": t} for j, s, d, t in cur.fetchall()]

    def last_heartbeat(self, job: str) -> datetime | None:
        with self.conn.cursor() as cur:
            cur.execute("SELECT max(started_at) FROM job_logs WHERE job = %s AND status = 'heartbeat'", (job,))
            return cur.fetchone()[0]

    def score_map(self, on_date: date, horizon: str) -> dict[str, float]:
        """名單用分數（含被排除的股票，供族群排行顯示）。"""
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT stock_id, total FROM scores WHERE date = %s AND horizon = %s AND total IS NOT NULL",
                (on_date, horizon),
            )
            return {s: float(t) for s, t in cur.fetchall()}

    def alerts_sent(self, run_date: date) -> set[str]:
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT detail->'alerts_sent' FROM job_logs WHERE run_date = %s AND job IN ('notify', 'alert') "
                "AND status = 'success' AND detail ? 'alerts_sent'",
                (run_date,),
            )
            return {a for (lst,) in cur.fetchall() for a in (lst or [])}

    def reported_signals(self, run_date: date) -> dict[str, list[str]] | None:
        """當天已送出的每日報告裡有哪些訊號（晚間補抓比對用）；沒有紀錄時回傳 None。"""
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT detail FROM job_logs WHERE run_date = %s AND job = 'notify' AND status = 'success' "
                "AND (detail->>'report_sent')::boolean AND detail ? 'reported_buys' "
                "ORDER BY started_at DESC LIMIT 1",
                (run_date,),
            )
            row = cur.fetchone()
        if not row:
            return None
        return {"buys": row[0].get("reported_buys") or [], "sells": row[0].get("reported_sells") or []}

    def report_sent(self, run_date: date) -> bool:
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT 1 FROM job_logs WHERE run_date = %s AND job = 'notify' AND status = 'success' "
                "AND (detail->>'report_sent')::boolean LIMIT 1",
                (run_date,),
            )
            return cur.fetchone() is not None

    # ---------- 持股與交易日誌（第 7 階段） ----------
    def holding_ids(self) -> list[str]:
        with self.conn.cursor() as cur:
            cur.execute("SELECT stock_id FROM holdings ORDER BY stock_id")
            return [r[0] for r in cur.fetchall()]

    def holding(self, stock_id: str) -> dict | None:
        cols = ("stock_id", "shares", "avg_cost", "opened_date", "stop_loss", "take_profit", "highest_close")
        with self.conn.cursor() as cur:
            cur.execute(f"SELECT {', '.join(cols)} FROM holdings WHERE stock_id = %s", (stock_id,))
            row = cur.fetchone()
        if not row:
            return None
        d = dict(zip(cols, row, strict=True))
        for k in ("avg_cost", "stop_loss", "take_profit", "highest_close"):
            d[k] = None if d[k] is None else float(d[k])
        return d

    def holdings(self) -> list[dict]:
        return [h for sid in self.holding_ids() if (h := self.holding(sid))]

    def save_holding(self, h: dict) -> None:
        with self.conn.cursor() as cur:
            cur.execute(
                "INSERT INTO holdings (stock_id, shares, avg_cost, opened_date, stop_loss, take_profit, highest_close, "
                "updated_at) VALUES (%s, %s, %s, %s, %s, %s, %s, now()) ON CONFLICT (stock_id) DO UPDATE SET "
                "shares = EXCLUDED.shares, avg_cost = EXCLUDED.avg_cost, opened_date = EXCLUDED.opened_date, "
                "stop_loss = EXCLUDED.stop_loss, take_profit = EXCLUDED.take_profit, "
                "highest_close = EXCLUDED.highest_close, updated_at = now()",
                (h["stock_id"], h["shares"], h["avg_cost"], h["opened_date"], h.get("stop_loss"),
                 h.get("take_profit"), h.get("highest_close")),
            )

    def delete_holding(self, stock_id: str) -> None:
        with self.conn.cursor() as cur:
            cur.execute("DELETE FROM holdings WHERE stock_id = %s", (stock_id,))

    def insert_trade(self, t: dict) -> int:
        with self.conn.cursor() as cur:
            cur.execute(
                "INSERT INTO trades (stock_id, date, side, price, shares, fee, tax, score_snapshot, signal_snapshot, "
                "note) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING trade_id",
                (t["stock_id"], t["date"], t["side"], t["price"], t["shares"], t["fee"], t["tax"],
                 _adapt(t.get("score_snapshot")), _adapt(t.get("signal_snapshot")), t.get("note")),
            )
            return cur.fetchone()[0]

    def trades(self, until: date | None = None) -> list[dict]:
        cols = ("trade_id", "stock_id", "date", "side", "price", "shares", "fee", "tax", "score_snapshot",
                "signal_snapshot", "note")
        with self.conn.cursor() as cur:
            cur.execute(
                f"SELECT {', '.join(cols)} FROM trades WHERE (%s::date IS NULL OR date <= %s) "
                "ORDER BY date, trade_id",
                (until, until),
            )
            out = []
            for r in cur.fetchall():
                d = dict(zip(cols, r, strict=True))
                for k in ("price", "fee", "tax"):
                    d[k] = float(d[k])
                out.append(d)
            return out

    def latest_scores(self, stock_id: str, as_of: date) -> dict[str, dict]:
        """as_of 當天（含）以前最近一天的短線、中長線分數。"""
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT DISTINCT ON (horizon) horizon, date, total, fundamental, technical, chips, status, "
                "breakdown->'finnhub' FROM scores "
                "WHERE stock_id = %s AND date <= %s ORDER BY horizon, date DESC",
                (stock_id, as_of),
            )
            return {
                h: {"date": d.isoformat(), "total": _f(t), "fundamental": _f(f), "technical": _f(te), "chips": _f(c),
                    "status": st, **({"finnhub": events} if events else {})}
                for h, d, t, f, te, c, st, events in cur.fetchall()
            }

    def latest_signal(self, stock_id: str, side: str, start: date, end: date) -> dict | None:
        cols = ("date", "horizon", "triggers", "entry_low", "entry_high", "stop_loss", "take_profit",
                "suggested_lots", "reason")
        with self.conn.cursor() as cur:
            cur.execute(
                f"SELECT {', '.join(cols)} FROM eligible_signals WHERE stock_id = %s AND side = %s "
                "AND date BETWEEN %s AND %s "
                "ORDER BY date DESC, horizon DESC LIMIT 1",
                (stock_id, side, start, end),
            )
            row = cur.fetchone()
        if not row:
            return None
        d = dict(zip(cols, row, strict=True))
        d["date"] = d["date"].isoformat()
        for k in ("entry_low", "entry_high", "stop_loss", "take_profit"):
            d[k] = _f(d[k])
        return d

    def price_history(self, stock_id: str, start: date, end: date) -> list[tuple[date, float]]:
        return [(d, c) for _s, d, c in self.closes([stock_id], start, end)]

    def set_setting(self, key: str, value: Any) -> None:
        with self.conn.cursor() as cur:
            cur.execute(
                "INSERT INTO settings (key, value, updated_at) VALUES (%s, %s, now()) "
                "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()",
                (key, json.dumps(value, ensure_ascii=False)),
            )


    def set_pledge_ratios(self, ratios: dict[str, float], as_of: date) -> int:
        """只更新彙總表中明列的公司，包括明列的零值。舊表不可蓋掉較新的數據。"""
        if not ratios:
            return 0
        with self.conn.cursor() as cur:
            cur.execute(
                "UPDATE stocks s SET pledge_ratio=x.ratio, pledge_date=%s "
                "FROM unnest(%s::text[],%s::numeric[]) AS x(stock_id,ratio) WHERE s.stock_id=x.stock_id "
                "AND (s.pledge_date IS NULL OR s.pledge_date < %s OR "
                "(s.pledge_date = %s AND s.pledge_ratio IS NULL))",
                (as_of, list(ratios), list(ratios.values()), as_of, as_of))
            return cur.rowcount

    def market_caps(self, ids: list[str]) -> dict[str, float | None]:
        if not ids:
            return {}
        with self.conn.cursor() as cur:
            cur.execute("SELECT stock_id, market_cap FROM stocks WHERE stock_id = ANY(%s)", (ids,))
            return {s: (float(c) if c is not None else None) for s, c in cur.fetchall()}

    def adjustments(self, ids: list[str]) -> dict[str, list[tuple[date, float]]]:
        """{stock_id: [(日期, 調整係數 = 參考價 ÷ 前一日收盤)]}，同一天多筆相乘。"""
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT stock_id, date, before_price, after_price FROM price_adjustments WHERE stock_id = ANY(%s) "
                "ORDER BY stock_id, date",
                (ids,),
            )
            out: dict[str, dict[date, float]] = {}
            for sid, d, before, after in cur.fetchall():
                f = out.setdefault(sid, {})
                f[d] = f.get(d, 1.0) * float(after) / float(before)
            return {sid: sorted(v.items()) for sid, v in out.items()}

    # ---------- 每日盤勢總結 ----------
    def previous_trade_date(self, as_of: date) -> date | None:
        """as_of 之前最近一個有全市場行情的交易日（以加權指數序列為準，沒有時用股價表）。"""
        with self.conn.cursor() as cur:
            cur.execute("SELECT max(date) FROM market_series WHERE series = 'taiex' AND date < %s", (as_of,))
            d = cur.fetchone()[0]
            if d is None:
                cur.execute("SELECT max(date) FROM daily_prices WHERE date < %s", (as_of,))
                d = cur.fetchone()[0]
            return d

    def market_snapshot(self, as_of: date, prev: date) -> list[dict]:
        """全市場當日與前一交易日收盤（寬度、權值股貢獻、族群漲跌用）。"""
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT p.stock_id, s.name, s.market, s.shares, p.close, q.close, p.turnover "
                "FROM daily_prices p JOIN stocks s USING (stock_id) "
                "LEFT JOIN daily_prices q ON q.stock_id = p.stock_id AND q.date = %s "
                "WHERE p.date = %s AND p.close IS NOT NULL",
                (prev, as_of),
            )
            cols = ("stock_id", "name", "market", "shares", "close", "prev_close", "turnover")
            return [{**dict(zip(cols, r, strict=True)), "close": _f(r[4]), "prev_close": _f(r[5]),
                     "turnover": _f(r[6]), "shares": int(r[3]) if r[3] else None} for r in cur.fetchall()]

    def turnover_totals(self, start: date, end: date, market: str = "twse") -> dict[date, tuple[float, int]]:
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT p.date, sum(p.turnover), count(*) FROM daily_prices p JOIN stocks s USING (stock_id) "
                "WHERE s.market = %s AND p.date BETWEEN %s AND %s GROUP BY p.date",
                (market, start, end),
            )
            return {d: (float(v or 0), int(n)) for d, v, n in cur.fetchall()}

    def flow_totals(self, start: date, end: date, market: str = "twse") -> dict[date, dict[str, float]]:
        """三大法人買賣超金額（估算：股數 × 收盤價），只取當天有全市場法人資料的日期。"""
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT c.date, sum(c.foreign_net * p.close), sum(c.trust_net * p.close), sum(c.dealer_net * p.close), "
                "count(*) FILTER (WHERE c.foreign_net IS NOT NULL) "
                "FROM chips c JOIN daily_prices p USING (stock_id, date) JOIN stocks s USING (stock_id) "
                "WHERE s.market = %s AND c.date BETWEEN %s AND %s GROUP BY c.date",
                (market, start, end),
            )
            rows = cur.fetchall()
        if not rows:
            return {}
        full = max(n for *_x, n in rows)
        return {d: {"foreign": float(f or 0), "trust": float(t or 0), "dealer": float(dl or 0), "count": n}
                for d, f, t, dl, n in rows if n >= full * 0.8}

    def foreign_top(self, as_of: date, n: int) -> dict[str, list[dict]]:
        """當日外資買超、賣超金額（估算）前 n 名。"""
        sql = ("SELECT c.stock_id, s.name, c.foreign_net * p.close AS v, c.foreign_net FROM chips c "
               "JOIN daily_prices p USING (stock_id, date) JOIN stocks s USING (stock_id) "
               "WHERE c.date = %s AND c.foreign_net IS NOT NULL ORDER BY v {} NULLS LAST LIMIT %s")
        out: dict[str, list[dict]] = {}
        with self.conn.cursor() as cur:
            for key, order in (("buy", "DESC"), ("sell", "ASC")):
                cur.execute(sql.format(order), (as_of, n))
                out[key] = [{"stock_id": sid, "name": name, "value": round(float(v)), "shares": int(sh)}
                            for sid, name, v, sh in cur.fetchall()
                            if v is not None and ((float(v) > 0) == (key == "buy"))]
        return out

    def market_news(self, since: datetime, until: datetime, limit: int) -> list[dict]:
        """盤勢與產業新聞（同一篇文章被多個主題收進來時只留一筆）。"""
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT DISTINCT ON (title) title, source, url, published_at, scope, topic, is_major_negative, summary "
                "FROM news WHERE scope IN ('market', 'group') AND published_at BETWEEN %s AND %s "
                "ORDER BY title, published_at DESC",
                (since, until),
            )
            cols = ("title", "source", "url", "published_at", "scope", "topic", "is_major_negative", "summary")
            rows = [dict(zip(cols, r, strict=True)) for r in cur.fetchall()]
        # 盤勢分類優先、再依時間新到舊
        rows.sort(key=lambda r: (r["scope"] != "market", -r["published_at"].timestamp()))
        return rows[:limit]

    def save_summary(self, on_date: date, facts: dict, reasons: list, plan: dict, narrative: str,
                     generated_by: str) -> None:
        with self.conn.cursor() as cur:
            cur.execute(
                "INSERT INTO daily_summaries (date, facts, reasons, plan, narrative, generated_by, updated_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, now()) ON CONFLICT (date) DO UPDATE SET facts = EXCLUDED.facts, "
                "reasons = EXCLUDED.reasons, plan = EXCLUDED.plan, narrative = EXCLUDED.narrative, "
                "generated_by = EXCLUDED.generated_by, updated_at = now()",
                (on_date, _adapt(facts), _adapt(reasons), _adapt(plan), narrative, generated_by),
            )

    def daily_summary(self, on_date: date) -> dict | None:
        with self.conn.cursor() as cur:
            cur.execute("SELECT facts, reasons, plan, narrative, generated_by, updated_at FROM verified_daily_summaries "
                        "WHERE date = %s", (on_date,))
            row = cur.fetchone()
        if not row:
            return None
        return dict(zip(("facts", "reasons", "plan", "narrative", "generated_by", "updated_at"), row, strict=True))


def _f(x: Any) -> float | None:
    return None if x is None else float(x)

