"""收盤後的台股公開資料更新、品質檢查與缺漏修復。"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, timedelta

from engine.config import Settings
from engine.odd_history import fill as fill_odd_lots
from engine.pledge_history import fill as fill_pledges
from engine.quality import QualityReport, check_chips, check_price_jumps, check_prices
from engine.repository import UPSERT_SPECS, Repository
from engine.sources import archive, bulk_statements, official, statements
from engine.sources.common import SourceError
from engine.sources.exchanges import ExchangeClient
from engine.status_history import sync as sync_status

log = logging.getLogger(__name__)

MIN_MARKET_ROWS = 1500  # 上市＋上櫃普通股約 1,800 檔，低於此數視為資料不完整


@dataclass
class FetchResult:
    trade_date: date
    market_open: bool = True
    counts: dict[str, int] = field(default_factory=dict)
    quality: QualityReport = field(default_factory=QualityReport)

    def to_dict(self) -> dict:
        return {
            "trade_date": self.trade_date.isoformat(),
            "market_open": self.market_open,
            "counts": self.counts,
            "quality": self.quality.to_dict(),
        }


def universe(settings: Settings, repo: Repository) -> list[str]:
    if settings.enabled("full_market_scan"):
        return repo.all_stock_ids()
    ids = repo.watchlist()
    limit = settings.plan.watchlist_limit
    if limit and len(ids) > limit:
        log.warning("自選股 %d 檔超過免費模式上限 %d，只處理前 %d 檔", len(ids), limit, limit)
        ids = ids[:limit]
    # 持股一定要追蹤（評分、濾網、賣出提醒），即使已從自選股移除
    held = repo.holding_ids()
    return sorted(set(ids) | set(held)) if held else ids


def fetch_daily(
    settings: Settings, repo: Repository, exchange: ExchangeClient, trade_date: date
) -> FetchResult:
    result = FetchResult(trade_date)
    if trade_date.weekday() >= 5:
        result.market_open = False
        return result

    # 1. 全市場行情（免費），同時更新股票清單
    prices = exchange.daily_prices(trade_date)
    # 上市、上櫃各自判斷：兩邊更新時間不同（2026-11-09 櫃買已更新、證交所尚未更新）
    latest_by_market: dict[str, date] = {}
    for r in prices:
        m = r["market"]
        if m not in latest_by_market or r["date"] > latest_by_market[m]:
            latest_by_market[m] = r["date"]
    stale = [m for m in ("twse", "tpex") if latest_by_market.get(m) != trade_date]
    if stale:
        # 官方最新資料不是今天：休市日，或其中一個市場尚未更新
        result.market_open = False
        result.counts["latest_available"] = {m: d.isoformat() for m, d in latest_by_market.items()}
        return result
    prices = [r for r in prices if r["date"] == trade_date]

    known = repo.known_stock_ids()
    new_stocks = [
        {"stock_id": r["stock_id"], "name": r["name"], "market": r["market"]}
        for r in prices
        if r["stock_id"] not in known
    ]
    if new_stocks:
        repo.upsert_stocks(new_stocks)
    result.counts["prices"] = repo.upsert("daily_prices", prices)
    result.counts["market_caps"] = repo.update_market_caps(trade_date)

    ids = universe(settings, repo)
    result.quality = check_prices(prices, trade_date, ids, MIN_MARKET_ROWS)

    # 2. 估值、法人、融資券（免費，全市場）
    known = repo.known_stock_ids()
    valuations = [r for r in exchange.valuations(trade_date) if r["stock_id"] in known and r["date"] == trade_date]
    result.counts["valuations"] = repo.upsert("valuations", valuations)

    inst = [r for r in exchange.institutional(trade_date) if r["stock_id"] in known and r["date"] == trade_date]
    result.counts["institutional"] = repo.upsert_chips(inst)
    _merge(result.quality, check_chips(inst, ids, "三大法人"))

    margin = [r for r in exchange.margin(trade_date) if r["stock_id"] in known]
    result.counts["margin"] = repo.upsert_chips(margin)
    # 當日融資融券依市場分開計數：櫃買比證交所晚公布（2026-11-11 證交所 21:09 已有、櫃買要到 22 點後）
    for m in ("twse", "tpex"):
        result.counts[f"margin_today_{m}"] = sum(1 for r in margin if r["date"] == trade_date and r.get("market") == m)
    result.counts["margin_today"] = result.counts["margin_today_twse"] + result.counts["margin_today_tpex"]
    # 證交所融資券晚間才公布、OpenAPI 晚一個交易日，當天缺資料屬正常：只列警告，不暫停訊號
    margin_check = check_chips([r for r in margin if r["date"] == trade_date], ids, "當日融資融券")
    result.quality.warnings.extend(margin_check.errors + margin_check.warnings)

    # 借券賣出餘額（外資避險、放空的主要管道）；缺資料只列警告
    try:
        sbl = [r for r in exchange.securities_lending(trade_date) if r["stock_id"] in known]
        result.counts["sbl"] = repo.upsert_chips(sbl)
    except Exception as e:
        result.quality.warnings.append(f"借券賣出餘額抓取失敗：{e}")

    # 上市、上櫃按各自的出表日保存月報。OpenAPI 可補上月報尚未提供的較新彙總表。
    result.counts.update(fill_pledges(repo, exchange, trade_date, result.quality.warnings))
    try:
        ratios, as_of = exchange.pledge_ratios()
        if as_of and as_of > trade_date:
            result.quality.warnings.append("董監質押彙總表晚於指定交易日，保留既有資料")
        elif as_of:
            result.counts["pledge"] = repo.set_pledge_ratios({k: v for k, v in ratios.items() if k in known}, as_of)
    except Exception as e:
        result.quality.warnings.append(f"董監質押比抓取失敗：{e}")

    # 3. 交易狀態（處置、注意、全額交割）
    try:
        with repo.conn.transaction():
            excluded = settings.risk["liquidity"].get("exclude_status") or ()
            result.counts.update(sync_status(repo, exchange, trade_date, result.quality.warnings, excluded=excluded))
    except Exception as e:  # 公告格式異動不影響主流程
        result.quality.warnings.append(f"處置／注意／全額交割股抓取失敗：{e}")

    # 4. 月營收與季報、外資持股與近期籌碼缺口
    warnings = result.quality.warnings
    result.counts["financials"] = refresh_financials(repo, exchange, ids, trade_date, warnings)
    missing_markets = missing_market_dates(repo, ids, trade_date)
    result.counts.update(repair_recent_reports(repo, exchange, ids, trade_date, warnings, missing_markets))
    result.counts.update(refresh_chips(repo, exchange, ids, trade_date, warnings, missing_markets))
    # 盤中零股只用於回測成交對照，來源未發布時不阻擋一般交易訊號。
    result.counts.update(fill_odd_lots(repo, exchange, ids, trade_date - timedelta(days=10), trade_date,
                                       warnings, limit=4))

    # 5. 參考價也包含績效比較基準 0050，避免分割誤算跌幅。
    result.counts["adjustments"] = refresh_adjustments(
        repo, exchange, [*ids, "0050"], trade_date - timedelta(days=14), trade_date, warnings)

    # 6. 跳空檢查（警告）
    yesterday = _previous_closes(repo, ids, trade_date)
    today = {r["stock_id"]: r["close"] for r in prices if r["stock_id"] in set(ids)}
    result.quality.warnings.extend(check_price_jumps(today, yesterday))
    return result


def _merge(target: QualityReport, other: QualityReport) -> None:
    target.errors.extend(other.errors)
    target.warnings.extend(other.warnings)


def _previous_closes(repo: Repository, ids: list[str], trade_date: date) -> dict[str, float]:
    if not ids:
        return {}
    with repo.conn.cursor() as cur:
        cur.execute(
            "SELECT DISTINCT ON (stock_id) stock_id, close FROM daily_prices "
            "WHERE stock_id = ANY(%s) AND date < %s ORDER BY stock_id, date DESC",
            (ids, trade_date),
        )
        return {s: float(c) for s, c in cur.fetchall() if c is not None}


def expected_revenue_period(today: date) -> str:
    """今天應該已經能取得的最新月營收期別（上個月）。"""
    first = today.replace(day=1)
    prev = first - timedelta(days=1)
    return f"{prev.year:04d}-{prev.month:02d}"


def expected_quarter_period(today: date) -> str:
    """依法定期限推算今天應已公布的最新季別。"""
    y = today.year
    deadlines = [(date(y, 3, 31), f"{y - 1}Q4"), (date(y, 5, 15), f"{y}Q1"),
                 (date(y, 8, 14), f"{y}Q2"), (date(y, 11, 14), f"{y}Q3")]
    latest = f"{y - 1}Q3"
    for deadline, period in deadlines:
        if today >= deadline:
            latest = period
    return latest


DATA_ERRORS = (SourceError, ValueError, KeyError, TypeError, AttributeError, IndexError)


def missing_financials(repo, ids: list[str], kind: str, period: str) -> set[str]:
    with repo.conn.cursor() as cur:
        cur.execute(
            "SELECT stock_id FROM financials WHERE stock_id = ANY(%s) AND period_type = %s AND period = %s "
            "AND CASE WHEN period_type='month' THEN metrics->>'revenue' IS NOT NULL "
            "ELSE metrics->>'EPS' IS NOT NULL AND metrics->>'TotalAssets' IS NOT NULL "
            "AND COALESCE(metrics->>'IncomeAfterTaxes',metrics->>'IncomeAfterTax') IS NOT NULL END",
            (ids, kind, period))
        return set(ids) - {r[0] for r in cur.fetchall()}


def fill_month(repo, exchange, markets: dict[str, str], month: date, today: date, warnings: list[str],
               *, latest: bool = False) -> int:
    period = month.strftime("%Y-%m")
    missing = missing_financials(repo, list(markets), "month", period)
    rows = {}
    if latest and missing:
        try:
            rows = {s: r for s, r in official.monthly_revenue(exchange, today, period).items() if s in missing}
        except DATA_ERRORS as exc:
            warnings.append(f"{period} 營收彙總讀取失敗 {exc}")
    if statements.revenue_published_date(month.year, month.month) <= today:
        for m in ("twse", "tpex"):
            wanted = {sid for sid in missing if markets[sid] == m} - rows.keys()
            for part in (0, 1):
                if not wanted:
                    break
                try:
                    data = statements.revenue_archive(exchange, m, month, part)
                    rows.update({r["stock_id"]: r for r in data if r["stock_id"] in wanted})
                    wanted -= rows.keys()
                except DATA_ERRORS as exc:
                    warnings.append(f"{m} {period} 月營收第 {part+1} 表讀取失敗 {exc}")
        # 歷史彙總表可能漏掉已終止上市櫃的公司。限制個股查詢量，故障時停止追查。
        pending = sorted(missing - rows.keys())
        if len(pending) > 4:
            offset = (today.toordinal() * 4) % len(pending)
            pending = pending[offset:] + pending[:offset]
        unreported = set()
        for sid in pending[:4]:
            try:
                rows[sid] = statements.company_revenue(exchange, sid, month)
            except statements.VoluntaryDisclosure:
                continue
            except statements.StatementUnavailable:
                unreported.add(sid)
            except DATA_ERRORS as exc:
                warnings.append(f"{sid} {period} 個股月營收讀取失敗 {exc}")
                break
        following = (month.replace(day=1) + timedelta(days=31)).replace(day=1)
        if unreported and statements.revenue_published_date(following.year, following.month) <= today:
            for m in ("twse", "tpex"):
                wanted = {s for s in unreported if markets[s] == m}
                for part in (0, 1):
                    if not wanted:
                        break
                    try:
                        data = statements.revenue_archive(exchange, m, following, part, previous=True)
                        rows.update({r["stock_id"]: r for r in data if r["stock_id"] in wanted
                                     and r["period"] == period and r["published_date"] <= today})
                        wanted -= rows.keys()
                    except DATA_ERRORS as exc:
                        warnings.append(f"{m} {period} 次月表讀取失敗 {exc}")
                        break
        for m in ("twse", "tpex"):
            remaining = sum(markets[sid] == m for sid in missing - rows.keys())
            if remaining:
                warnings.append(f"{m} {period} 還有 {remaining} 檔無月營收")
    return repo.upsert("financials", rows.values(), missing_only=True)


def refresh_financials(repo: Repository, exchange: ExchangeClient, ids: list[str], today: date,
                       warnings: list[str]) -> int:
    if not ids:
        return 0
    markets = repo.stock_markets(ids)
    month = (today.replace(day=1) - timedelta(days=1)).replace(day=1)
    count = fill_month(repo, exchange, markets, month, today, warnings, latest=True)
    previous = (month - timedelta(days=1)).replace(day=1)
    count += fill_month(repo, exchange, markets, previous, today, warnings)
    want = expected_quarter_period(today)
    missing = missing_financials(repo, ids, "quarter", want)
    bulk = bulk_statements.bulk_quarters(exchange, sorted(missing), want, {}, warnings)
    if bulk:
        count += repo.upsert("financials", bulk, missing_only=True)
    todo = sorted(missing - {row["stock_id"] for row in bulk})
    # 晚公告的公司不阻擋其餘公司，隔天更換取件起點。
    if len(todo) > 4:
        offset = (today.toordinal() * 4) % len(todo)
        todo = todo[offset:] + todo[:offset]
    # 避免服務長時間中斷或全市場模式拖垮每日收盤報告。已完成者下次會跳過。
    failures = 0
    for i, sid in enumerate(todo):
        if failures >= 4 or i >= 120:
            warnings.append(f"{want} 剩餘 {len(todo) - i} 檔季報待下次補抓")
            break
        try:
            row = statements.fetch_quarter(exchange, sid, want)
        except DATA_ERRORS as exc:
            warnings.append(f"{sid} {want} 季報未更新 {exc}")
            failures += 1
            continue
        failures = 0
        count += repo.upsert("financials", [row], missing_only=True)
        if (i + 1) % 10 == 0:
            repo.conn.commit()
    return count


def valid_history_patch(row, known, market: str, kind: str, warnings: list[str]) -> bool:
    """舊行情與估值只補缺欄。拒絕數字互相矛盾的日報，避免拼成不存在的交易紀錄。"""
    price = kind == "prices"
    columns = UPSERT_SPECS["daily_prices" if price else "valuations"][1]
    if price and (any((row.get(c) or 0) <= 0 for c in columns)
                  or not (row["low"] <= min(row["open"], row["close"]) <= max(row["open"], row["close"]) <= row["high"])):
        warnings.append(f"{market} {row['date']} {row['stock_id']} 成交價量不完整或超出當日範圍，略過補抓")
        return False
    if any(known.get(c) is not None and row.get(c) is not None and float(known[c]) != row[c] for c in columns):
        label = "行情" if price else "估值"
        warnings.append(f"{market} {row['date']} {row['stock_id']} {label}與已存欄位不一致，略過補抓")
        return False
    return any(known.get(c) is None and row.get(c) is not None for c in columns)


def missing_market_dates(repo, ids: list[str], today: date) -> dict[str, list[date]]:
    """找出只存到單一市場整批行情的日期。原本只存自選股的區間不擴大回補。"""
    if not ids:
        return {}
    rows = repo.conn.execute(
        "SELECT p.date,s.market,count(*),count(*) FILTER (WHERE NOT (p.stock_id=ANY(%s))) "
        "FROM daily_prices p JOIN stocks s USING(stock_id) WHERE p.date BETWEEN %s AND %s AND p.close>0 "
        "AND (s.listed_date IS NULL OR p.date>=s.listed_date) AND (s.delisted_date IS NULL OR p.date<s.delisted_date) "
        "GROUP BY p.date,s.market", (ids, today - timedelta(days=10), today))
    totals = {}
    outside = {}
    for day, market, total, extra in rows:
        totals[day] = totals.get(day, 0) + total
        outside.setdefault(day, {})[market] = extra
    # 用已完整入庫的交易日作基準。另一市場仍有整批資料，才補該日完全沒存到的那一邊。
    reference = [v for d, v in outside.items() if totals[d] >= MIN_MARKET_ROWS and v.get("twse") and v.get("tpex")]
    if not reference:
        return {}
    missing = {}
    for market, other in (("twse", "tpex"), ("tpex", "twse")):
        typical = min(v[other] for v in reference)
        missing[market] = [d for d, v in outside.items()
                           if d < today and not v.get(market) and v.get(other, 0) * 2 >= typical]
    return missing


def repair_recent_reports(repo, exchange, ids: list[str], today: date, warnings: list[str],
                          missing_markets: dict[str, list[date]] | None = None) -> dict[str, int]:
    """補最近十日內已收盤的舊報表。依市場、日期下載，沒有成交的日子不建立籌碼。"""
    counts = {key + "_history": 0 for key in ("prices", "valuations", "institutional", "margin")}
    if not ids:
        return counts
    start = today - timedelta(days=10)
    missing_markets = missing_markets or {}
    # 收盤行情全日漏抓時採用加權指數日曆。指數尚未更新時，已存的交易日仍可補缺。
    rows = repo.conn.execute(
        "WITH days AS (SELECT date FROM market_series WHERE series='taiex' AND date>=%s AND date<%s "
        "UNION SELECT date FROM daily_prices WHERE date>=%s AND date<%s AND close>0) "
        "SELECT d.date,s.market,s.stock_id,p.close,p.open,p.high,p.low,p.volume,p.turnover,"
        "v.pe,v.pb,v.dividend_yield,"
        "c.foreign_net IS NULL OR c.trust_net IS NULL OR c.dealer_net IS NULL,"
        "c.margin_balance IS NULL OR c.short_balance IS NULL "
        "FROM stocks s CROSS JOIN days d LEFT JOIN daily_prices p ON p.stock_id=s.stock_id AND p.date=d.date "
        "LEFT JOIN valuations v ON v.stock_id=s.stock_id AND v.date=d.date "
        "LEFT JOIN chips c ON c.stock_id=s.stock_id AND c.date=d.date "
        "WHERE (s.stock_id=ANY(%s) OR (s.market='twse' AND d.date=ANY(%s)) OR (s.market='tpex' AND d.date=ANY(%s))) "
        "AND (s.listed_date IS NULL OR d.date>=s.listed_date) AND (s.delisted_date IS NULL OR d.date<s.delisted_date)",
        (start, today, start, today, ids, missing_markets.get("twse", []), missing_markets.get("tpex", [])))
    gaps = {}
    partial = {}
    for day, market, sid, close, op, high, low, vol, turnover, pe, pb, dy, inst, margin in rows:
        batch = gaps.setdefault((day, market), {})
        if None in (close, op, high, low, vol, turnover):
            batch.setdefault("prices", set()).add(sid)
            partial["prices", sid, day] = dict(close=close, open=op, high=high, low=low, volume=vol, turnover=turnover)
        if pb is None or dy is None:
            batch.setdefault("valuations", set()).add(sid)
            partial["valuations", sid, day] = dict(pe=pe, pb=pb, dividend_yield=dy)
        if close is None or close <= 0:
            batch.setdefault("no_close", set()).add(sid)
        for key, missing in (("institutional", inst), ("margin", margin)):
            if missing:
                batch.setdefault(key, set()).add(sid)
    failures = 0
    for (day, market), batch in sorted(gaps.items(), reverse=True):
        no_close = batch.get("no_close", set())
        for key in ("prices", "valuations", "institutional", "margin"):
            missing = batch.get(key, set())
            if key != "prices":
                missing = missing - no_close
            if not missing:
                continue
            try:
                data = [r for r in archive.daily_archive(exchange, market, key, day)
                        if r["stock_id"] in missing and r["date"] == day]
            except DATA_ERRORS as exc:
                warnings.append(f"{market} {day} {key} 歷史日報補抓失敗 {exc}")
                failures += 1
                if failures >= 3:
                    warnings.append("歷史日報連續失敗，保留缺口至下次更新")
                    return counts
                continue
            failures = 0
            if key in ("prices", "valuations"):
                data = [r for r in data if valid_history_patch(r, partial[key, r["stock_id"], day], market, key, warnings)]
                if key == "prices":
                    no_close.difference_update(r["stock_id"] for r in data)
                table = "daily_prices" if key == "prices" else "valuations"
                n = repo.upsert(table, data, missing_only=True)
            else:
                n = repo.upsert_chips(data, missing_only=True)
            counts[key + "_history"] += n
    return counts


def refresh_chips(repo, exchange, ids: list[str], today: date, warnings: list[str],
                  missing_markets: dict[str, list[date]] | None = None) -> dict[str, int]:
    counts = {"shareholding": 0, "sbl_history": 0}
    if not ids:
        return counts
    tracked = set(ids)
    missing_markets = missing_markets or {}
    with repo.conn.cursor() as cur:
        cur.execute(
            "SELECT p.date, s.market, p.stock_id, c.foreign_holding_pct IS NULL, c.sbl_balance IS NULL "
            "FROM daily_prices p JOIN stocks s USING (stock_id) LEFT JOIN chips c USING (stock_id,date) "
            "WHERE p.date BETWEEN %s AND %s AND p.close > 0 "
            "AND (p.stock_id=ANY(%s) OR p.date=%s OR (s.market='twse' AND p.date=ANY(%s)) "
            "OR (s.market='tpex' AND p.date=ANY(%s))) "
            "AND (s.listed_date IS NULL OR p.date>=s.listed_date) "
            "AND (s.delisted_date IS NULL OR p.date<s.delisted_date) "
            "AND (c.foreign_holding_pct IS NULL OR c.sbl_balance IS NULL)",
            (today - timedelta(days=10), today, ids, today,
             missing_markets.get("twse", []), missing_markets.get("tpex", [])))
        gaps = {}
        for day, market, sid, missing_pct, missing_sbl in cur.fetchall():
            if missing_pct:
                gaps.setdefault((day, market, "shareholding"), set()).add(sid)
            if missing_sbl:
                gaps.setdefault((day, market, "sbl"), set()).add(sid)
    for (day, market, key), missing in sorted(gaps.items(), reverse=True):
        required = missing & tracked
        if not required and day not in missing_markets.get(market, []):
            continue  # 沿用自選股已需下載的當日整批資料，不為其他單一股票額外查詢。
        try:
            rows = []
            if key == "shareholding" and day == today:
                try:
                    rows = official.foreign_holdings(exchange, market, day)
                except DATA_ERRORS:
                    if market != "tpex":
                        raise
            valid = {r["stock_id"]: r for r in rows if r["date"] == day and r["stock_id"] in missing}
            if not valid or (market == "tpex" and required - valid.keys()):
                try:
                    for r in archive.daily_archive(exchange, market, key, day):
                        if r["date"] == day and r["stock_id"] in missing:
                            valid.setdefault(r["stock_id"], r)
                except DATA_ERRORS as exc:
                    if not valid:
                        raise
                    warnings.append(f"{market} {day} {key} 備援失敗，保留已取得的資料 {exc}")
            repo.upsert_chips(valid.values(), missing_only=True)
            total = len(required & valid.keys())
            if len(valid) > total:
                extra = key + "_market_extra"
                counts[extra] = counts.get(extra, 0) + len(valid) - total
            counts["shareholding" if key == "shareholding" else "sbl_history"] += total
            if key == "shareholding" and day == today:
                counts[f"foreign_holding_{market}"] = total
                if total < len(required):
                    warnings.append(f"{market} {day} 缺少 {len(required)-total} 檔外資持股比例")
        except DATA_ERRORS as exc:
            warnings.append(f"{market} {day} {key} 補抓失敗 {exc}")
    return counts


def refresh_adjustments(repo, exchange, ids: list[str], start: date, end: date, warnings: list[str]) -> int:
    count = 0
    markets = repo.stock_markets(ids)
    if "0050" in ids:
        markets["0050"] = "twse"
    for market in ("twse", "tpex"):
        wanted = {s for s, m in markets.items() if m == market}
        if not wanted:
            continue
        for kind in ("dividend", "split", "capital_reduction", "etf_split"):
            if kind == "etf_split" and "0050" not in wanted:
                continue
            for first, last in archive.action_ranges(market, kind, start, end):
                try:
                    rows = archive.actions(exchange, market, kind, first, last, wanted)
                except DATA_ERRORS as exc:
                    warnings.append(f"{market} {first} 至 {last} {kind} 參考價讀取失敗 {exc}")
                    continue
                count += repo.upsert("price_adjustments", rows, missing_only=True)
    return count
