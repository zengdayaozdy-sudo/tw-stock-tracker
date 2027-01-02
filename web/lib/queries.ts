import "server-only";
import { db } from "./db";
import { expectedReportPeriods, todayTaipei } from "./format";

// 資料表結構見 db/migrations。所有日期為台灣交易日（YYYY-MM-DD 字串）。

export type RuntimeConfig = {
  plan: string;
  plan_label: string;
  universe: string;
  watchlist_limit: number | null;
  features: Record<string, { label: string; enabled: boolean; hint?: string }>;
  risk: {
    costs: { commission_rate: number; commission_discount?: number; min_commission: number; tax_rate: number };
    stop_loss: { method: string; percent: number; bearish_market_percent: number; ma60_buffer?: number; max_percent?: number };
    exit: { signal_lookback_days: number; [k: string]: number };
    position: { lot_size: number; [k: string]: number };
    take_profit: Record<string, number>;
  };
  min_history_days: number;
  min_peers?: number;
  updated_at: string;
};

// 每日排程尚未同步設定前的預設值（與 config/*.yaml 初始值相同）
export const DEFAULT_CONFIG: RuntimeConfig = {
  plan: "free",
  plan_label: "免費模式",
  universe: "watchlist",
  watchlist_limit: 100,
  features: {},
  risk: {
    costs: { commission_rate: 0.001425, commission_discount: 1, min_commission: 20, tax_rate: 0.003 },
    stop_loss: { method: "percent", percent: 0.08, bearish_market_percent: 0.05, ma60_buffer: 0.01, max_percent: 0.15 },
    exit: { signal_lookback_days: 5 },
    position: { lot_size: 1000 },
    take_profit: {},
  },
  min_history_days: 240,
  min_peers: 3,
  updated_at: "",
};

export async function setting<T>(key: string, fallback: T): Promise<T> {
  const rows = await db()`SELECT value FROM settings WHERE key = ${key}`;
  return rows.length ? (rows[0].value as T) : fallback;
}

/** 總資金＝目前持股成本合計（與 engine Repository.total_capital 相同規則）；沒有持股時沿用最後一次算出的金額。 */
export async function totalCapital(): Promise<number> {
  const [row] = await db()`SELECT COALESCE(SUM(shares * avg_cost), 0)::float8 AS cost FROM holdings WHERE shares > 0`;
  const cost = Math.round(Number(row?.cost ?? 0));
  return cost > 0 ? cost : Number(await setting<number>("total_capital", 0));
}

/** 設定值的最後修改時間。 */
export async function settingsUpdated(keys: string[]): Promise<Record<string, Date>> {
  const rows = await db()`SELECT key, updated_at FROM settings WHERE key = ANY(${keys})`;
  return Object.fromEntries(rows.map((r) => [r.key as string, r.updated_at as Date]));
}

/** 各排程步驟最近一次成功完成的時間（資料更新時間）。 */
export async function dataUpdates(): Promise<Record<string, Date | undefined>> {
  const rows = await db()`
    SELECT DISTINCT ON (job) job, coalesce(finished_at, started_at) AS t FROM job_logs
    WHERE status = 'success' ORDER BY job, started_at DESC`;
  return Object.fromEntries(rows.map((r) => [r.job as string, r.t as Date]));
}

export type StockDataDates = {
  price: string | null;
  valuation: string | null;
  institutional: string | null;
  margin: string | null;
  foreign_holding: string | null;
  major_holder: string | null;
  month_period: string | null;
  month_published: string | null;
  quarter_period: string | null;
  quarter_published: string | null;
  news_checked: Date | null;
};

/** 個股各類資料的最新資料日期。 */
export async function stockDataDates(id: string): Promise<StockDataDates> {
  const rows = await db()`
    SELECT
      (SELECT max(date) FROM daily_prices WHERE stock_id = ${id} AND close IS NOT NULL) AS price,
      (SELECT max(date) FROM valuations WHERE stock_id = ${id}) AS valuation,
      (SELECT max(date) FROM chips WHERE stock_id = ${id} AND foreign_net IS NOT NULL) AS institutional,
      (SELECT max(date) FROM chips WHERE stock_id = ${id} AND margin_balance IS NOT NULL) AS margin,
      (SELECT max(date) FROM chips WHERE stock_id = ${id} AND foreign_holding_pct IS NOT NULL) AS foreign_holding,
      (SELECT max(date) FROM chips WHERE stock_id = ${id} AND major_holder_pct IS NOT NULL) AS major_holder,
      m.period AS month_period, m.published_date AS month_published,
      q.period AS quarter_period, q.published_date AS quarter_published,
      (SELECT max(judged_at) FROM news WHERE stock_id = ${id}) AS news_checked
    FROM (SELECT 1) one
    LEFT JOIN LATERAL (SELECT period, published_date FROM financials
      WHERE stock_id = ${id} AND period_type = 'month' ORDER BY period DESC LIMIT 1) m ON true
    LEFT JOIN LATERAL (SELECT period, published_date FROM financials
      WHERE stock_id = ${id} AND period_type = 'quarter' ORDER BY period DESC LIMIT 1) q ON true`;
  return rows[0] as StockDataDates;
}

export async function runtimeConfig(): Promise<{ config: RuntimeConfig; synced: boolean }> {
  const cfg = await setting<RuntimeConfig | null>("runtime_config", null);
  return { config: cfg ?? DEFAULT_CONFIG, synced: cfg !== null };
}

/** 最近一個有評分或大盤燈號的交易日。 */
export async function latestDate(): Promise<string | null> {
  const rows = await db()`
    SELECT max(d) AS d FROM (
      SELECT max(date) AS d FROM market m WHERE EXISTS (SELECT 1 FROM daily_prices p WHERE p.date=m.date AND p.close>0)
      UNION ALL
      SELECT max(date) FROM scores s WHERE EXISTS (SELECT 1 FROM daily_prices p WHERE p.date=s.date AND p.close>0)
    ) t`;
  return rows[0]?.d ?? null;
}

export type GroupStrength = {
  name: string;
  kind: string;
  members: string[];
  size: number;
  return_20: number | null;
  return_60: number | null;
  rel_return_20: number | null;
  rel_return_60: number | null;
  avg_score: number | null;
  composite: number | null;
  rank: number | null;
  weak: boolean;
};

export type LightInput = { label: string; vote: number; reason: string; missing?: boolean };

export type Rebound = {
  state: "none" | "attempt" | "confirmed";
  label: string;
  points: number;
  rally: { reason?: string; day?: number; gain?: number; low_date?: string; depth?: number; active?: boolean };
  evidence: Record<string, Record<string, any>>; // eslint-disable-line @typescript-eslint/no-explicit-any
  breadth: { adv_ratio?: number | null; pct_above_ma?: number | null; count?: number };
};

export async function market(date: string) {
  const rows = await db()`SELECT light, inputs, group_strength, rebound FROM market WHERE date = ${date}`;
  if (!rows.length) return null;
  const inputs = rows[0].inputs as Record<string, LightInput | number>;
  return {
    light: rows[0].light as string,
    total: (inputs.total as number) ?? null,
    inputs: Object.entries(inputs)
      .filter(([k, v]) => k !== "total" && typeof v === "object")
      .map(([k, v]) => ({ key: k, ...(v as LightInput) })),
    groups: (rows[0].group_strength as GroupStrength[]) ?? [],
    rebound: (rows[0].rebound as Rebound | null) ?? null,
  };
}

export type Signal = {
  stock_id: string;
  date: string;
  horizon: string;
  side: string;
  triggers: string[];
  entry_low: number | null;
  entry_high: number | null;
  stop_loss: number | null;
  take_profit: number | null;
  suggested_lots: number | null;
  reason: string;
  detail: Record<string, any>; // eslint-disable-line @typescript-eslint/no-explicit-any
};

export async function signalsOn(date: string, side: "buy" | "sell"): Promise<Signal[]> {
  return (await db()`
    SELECT stock_id, date, horizon, side, triggers, entry_low, entry_high, stop_loss, take_profit, suggested_lots,
           reason, detail
    FROM eligible_signals WHERE date = ${date} AND side = ${side}
    ORDER BY horizon DESC, (detail->'score'->>'total')::numeric DESC NULLS LAST, stock_id`) as unknown as Signal[];
}

export async function signalCorrections(date: string) {
  const rows = await db()`
    SELECT s.stock_id, t.name, count(DISTINCT s.horizon)::int AS withdrawn,
      array_agg(DISTINCT CASE r.kind WHEN 'attention' THEN '注意股'
        WHEN 'disposition' THEN '處置股' ELSE '全額交割股' END) AS reasons
    FROM signals s JOIN entry_restrictions r ON r.date=s.date AND r.stock_id=s.stock_id
    JOIN stocks t ON t.stock_id=s.stock_id
    WHERE s.date=${date} AND s.side='buy'
    GROUP BY s.stock_id, t.name ORDER BY s.stock_id`;
  return rows as unknown as { stock_id: string; name: string; withdrawn: number; reasons: string[] }[];
}

export async function latestJob(job: string, date: string) {
  const rows = await db()`
    SELECT status, detail, started_at, finished_at FROM verified_jobs WHERE job = ${job} AND run_date = ${date}
    ORDER BY started_at DESC, log_id DESC LIMIT 1`;
  return rows[0] as { status: string; detail: Record<string, any>; started_at: Date; finished_at: Date | null } | undefined; // eslint-disable-line @typescript-eslint/no-explicit-any
}

export async function latestJobAny(job: string) {
  const rows = await db()`
    SELECT run_date, status, detail, started_at FROM job_logs WHERE job = ${job}
    ORDER BY started_at DESC, log_id DESC LIMIT 1`;
  return rows[0] as { run_date: string; status: string; detail: Record<string, any>; started_at: Date } | undefined; // eslint-disable-line @typescript-eslint/no-explicit-any
}

export async function flagsOn(date: string, ids?: string[]) {
  const sql = db();
  const rows = ids
    ? await sql`SELECT stock_id, filter, kind, reason, detail FROM verified_screen_flags WHERE date = ${date} AND stock_id = ANY(${ids})`
    : await sql`SELECT stock_id, filter, kind, reason, detail FROM verified_screen_flags WHERE date = ${date}`;
  const out: Record<string, { filter: string; kind: string; reason: string; detail: any }[]> = {}; // eslint-disable-line @typescript-eslint/no-explicit-any
  for (const r of rows) (out[r.stock_id] ??= []).push({ filter: r.filter, kind: r.kind, reason: r.reason, detail: r.detail });
  return out;
}

export async function names(ids: string[]): Promise<Record<string, string>> {
  if (!ids.length) return {};
  const rows = await db()`SELECT stock_id, name FROM stocks WHERE stock_id = ANY(${ids})`;
  return Object.fromEntries(rows.map((r) => [r.stock_id, r.name]));
}

export type ScoreRow = {
  stock_id: string;
  horizon: string;
  total: number | null;
  fundamental: number | null;
  technical: number | null;
  chips: number | null;
  status: string;
  breakdown: Record<string, any>; // eslint-disable-line @typescript-eslint/no-explicit-any
};

export async function scoresOn(date: string, ids?: string[]): Promise<ScoreRow[]> {
  const sql = db();
  return (ids
    ? await sql`SELECT stock_id, horizon, total, fundamental, technical, chips, status, breakdown FROM scores
                WHERE date = ${date} AND stock_id = ANY(${ids})
                  AND EXISTS (SELECT 1 FROM daily_prices p WHERE p.date=${date} AND p.close>0)`
    : await sql`SELECT stock_id, horizon, total, fundamental, technical, chips, status, breakdown FROM scores
                WHERE date = ${date} AND EXISTS (SELECT 1 FROM daily_prices p WHERE p.date=${date} AND p.close>0)`) as unknown as ScoreRow[];
}

export async function holdingsDetail(date: string) {
  return await db()`
    SELECT h.stock_id, s.name, h.shares, h.avg_cost, h.opened_date, h.stop_loss, h.take_profit, h.highest_close,
      h.updated_at,
      (SELECT close FROM daily_prices p WHERE p.stock_id = h.stock_id AND p.date <= ${date} AND p.close IS NOT NULL
       ORDER BY p.date DESC LIMIT 1) AS close
    FROM holdings h JOIN stocks s USING (stock_id) ORDER BY h.stock_id`;
}

export async function stock(id: string) {
  const rows = await db()`
    SELECT stock_id, name, market, industry, market_cap, status, listed_date FROM stocks WHERE stock_id = ${id}`;
  return rows[0];
}

export async function priceHistory(id: string, days = 400) {
  return await db()`
    SELECT date, open, high, low, close, volume FROM daily_prices
    WHERE stock_id = ${id} AND close IS NOT NULL ORDER BY date DESC LIMIT ${days}`;
}

export async function stockSignals(id: string, limit = 60) {
  return (await db()`
    SELECT stock_id, date, horizon, side, triggers, entry_low, entry_high, stop_loss, take_profit, suggested_lots,
           reason, detail
    FROM eligible_signals WHERE stock_id = ${id} ORDER BY date DESC LIMIT ${limit}`) as unknown as Signal[];
}

export async function latestScores(id: string) {
  return (await db()`
    SELECT DISTINCT ON (horizon) date, stock_id, horizon, total, fundamental, technical, chips, status, breakdown
    FROM scores s WHERE stock_id = ${id} AND EXISTS (SELECT 1 FROM daily_prices p WHERE p.date=s.date AND p.close>0)
    ORDER BY horizon, date DESC`) as unknown as (ScoreRow & { date: string })[];
}

export async function stockNews(id: string, limit = 30) {
  return await db()`
    SELECT news_id, published_at, source, title, url, is_major_negative, event_type, confidence, summary, judged_by,
      judged_at
    FROM news WHERE stock_id = ${id} ORDER BY published_at DESC LIMIT ${limit}`;
}

/** 族群與盤勢消息（Yahoo股市 RSS 的族群關鍵字、盤勢分類；沒提到個別自選股的新聞）。利空優先。 */
export async function scopeNews(days = 3, limit = 60) {
  return (await db()`
    SELECT news_id, published_at, source, title, url, scope, topic, is_major_negative, event_type, confidence, summary,
      judged_by
    FROM news
    WHERE scope <> 'stock' AND published_at >= now() - make_interval(days => ${days})
    ORDER BY is_major_negative DESC NULLS LAST, published_at DESC LIMIT ${limit}`) as unknown as {
    news_id: string; published_at: Date; source: string; title: string; url: string | null; scope: "group" | "market";
    topic: string | null; is_major_negative: boolean | null; event_type: string | null; confidence: number | null;
    summary: string | null; judged_by: string | null;
  }[];
}

export async function stockEvents(id: string, from: string) {
  return await db()`
    SELECT event_id, date, event_type, note, source FROM events WHERE stock_id = ${id} AND date >= ${from}
    ORDER BY date LIMIT 30`;
}

export async function stockGroups(id: string) {
  return await db()`
    SELECT g.group_id, g.name, g.kind FROM groups g JOIN group_members m USING (group_id)
    WHERE m.stock_id = ${id} ORDER BY g.kind DESC, g.name`;
}

export async function watchlist() {
  return await db()`
    SELECT w.stock_id, s.name, s.industry, s.market, s.status, w.added_at,
      (SELECT count(*) FROM daily_prices p WHERE p.stock_id = w.stock_id)::int AS price_days
    FROM watchlist w JOIN stocks s USING (stock_id) ORDER BY w.stock_id`;
}

export type WatchItem = {
  stock_id: string;
  name: string;
  industry: string | null;
  market: string;
  status: string[];
  price_date: string | null;
  close: number | null;
  prev_close: number | null;
  short: number | null;
  long: number | null;
  score_status: string | null;
  price_days: number;
  groups: string[];
};

/** 自選股清單＋最新收盤、前一日收盤、最新短線／中長線分數與所屬自訂族群。 */
export async function watchlistDetail(): Promise<WatchItem[]> {
  return (await db()`
    WITH w AS (SELECT stock_id FROM watchlist),
    last AS (
      SELECT DISTINCT ON (p.stock_id) p.stock_id, p.date, p.close FROM daily_prices p JOIN w USING (stock_id)
      WHERE p.close IS NOT NULL ORDER BY p.stock_id, p.date DESC),
    prev AS (
      SELECT DISTINCT ON (p.stock_id) p.stock_id, p.close FROM daily_prices p JOIN last l USING (stock_id)
      WHERE p.date < l.date AND p.close IS NOT NULL ORDER BY p.stock_id, p.date DESC),
    sc AS (
      SELECT stock_id,
        max(total) FILTER (WHERE horizon = 'short') AS short,
        max(total) FILTER (WHERE horizon = 'long') AS long,
        min(status) AS score_status
      FROM scores WHERE date = (SELECT max(date) FROM scores s WHERE EXISTS
        (SELECT 1 FROM daily_prices p WHERE p.date=s.date AND p.close>0)) AND stock_id IN (SELECT stock_id FROM w)
      GROUP BY stock_id)
    SELECT w.stock_id, s.name, s.industry, s.market, s.status,
      last.date AS price_date, last.close, prev.close AS prev_close,
      sc.short, sc.long, sc.score_status,
      (SELECT count(*) FROM daily_prices p WHERE p.stock_id = w.stock_id)::int AS price_days,
      coalesce((SELECT array_agg(g.name ORDER BY g.name) FROM group_members m JOIN groups g USING (group_id)
                WHERE m.stock_id = w.stock_id AND g.kind = 'custom'), '{}') AS groups
    FROM w JOIN stocks s USING (stock_id)
    LEFT JOIN last USING (stock_id) LEFT JOIN prev USING (stock_id) LEFT JOIN sc USING (stock_id)
    ORDER BY w.stock_id`) as unknown as WatchItem[];
}

export async function groupsWithMembers() {
  return await db()`
    SELECT g.group_id, g.name, g.kind,
      coalesce(array_agg(m.stock_id ORDER BY m.stock_id) FILTER (WHERE m.stock_id IS NOT NULL), '{}') AS members
    FROM groups g LEFT JOIN group_members m USING (group_id)
    GROUP BY g.group_id ORDER BY g.kind DESC, g.name`;
}

export async function groupByName(name: string) {
  const rows = await db()`SELECT group_id, name, kind FROM groups WHERE name = ${name}`;
  return rows[0];
}

export async function groupMembers(groupId: number) {
  return await db()`
    SELECT m.stock_id, s.name, s.status FROM group_members m JOIN stocks s USING (stock_id)
    WHERE m.group_id = ${groupId} ORDER BY m.stock_id`;
}

export async function trades() {
  return await db()`
    SELECT trade_id, stock_id, date, side, price, shares, fee, tax, score_snapshot, signal_snapshot, note, created_at
    FROM trades ORDER BY date DESC, trade_id DESC`;
}

export async function seriesBetween(series: string, start: string, end: string) {
  const rows = await db()`
    SELECT date, value FROM market_series WHERE series = ${series} AND date BETWEEN ${start} AND ${end} ORDER BY date`;
  return rows.map((r) => [r.date, r.value] as [string, number]);
}

export async function priceAdjustments(id: string): Promise<[string, number][]> {
  const rows = await db()`
    SELECT date, before_price, after_price FROM price_adjustments WHERE stock_id = ${id} ORDER BY date`;
  return rows.map((r) => [r.date, r.after_price / r.before_price] as [string, number]);
}

export async function lastCloses(ids: string[], date: string): Promise<Record<string, number>> {
  if (!ids.length) return {};
  const rows = await db()`
    SELECT DISTINCT ON (stock_id) stock_id, close FROM daily_prices
    WHERE stock_id = ANY(${ids}) AND date <= ${date} AND close IS NOT NULL ORDER BY stock_id, date DESC`;
  return Object.fromEntries(rows.map((r) => [r.stock_id, r.close]));
}

export async function jobsRecent(days = 14) {
  return await db()`
    SELECT log_id, job, run_date, status, detail, started_at, finished_at FROM job_logs
    WHERE started_at > now() - make_interval(days => ${days}) AND status <> 'heartbeat'
    ORDER BY started_at DESC LIMIT 200`;
}

/** 行情按最新個股或加權指數交易日核對。財報按應有期別，整期缺漏不回退。 */
export async function sourceCoverage() {
  const today = todayTaipei();
  const { revenue, quarter } = expectedReportPeriods(today);
  const [row] = await db()`
    WITH tracked AS (SELECT stock_id FROM watchlist UNION SELECT stock_id FROM holdings WHERE shares > 0),
    latest AS (SELECT greatest(
      (SELECT max(date) FROM daily_prices WHERE date <= ${today}::date),
      (SELECT max(date) FROM market_series WHERE series = 'taiex' AND date <= ${today}::date)
    ) AS day),
    pledged AS (
      SELECT s.stock_id, s.market, s.pledge_date AS day,
             (SELECT max(h.period) FROM pledge_history h
              WHERE h.stock_id=s.stock_id AND h.published_date=s.pledge_date) AS report_month
      FROM stocks s JOIN tracked USING (stock_id)
      WHERE s.pledge_ratio BETWEEN 0 AND 100 AND s.pledge_date <= ${today}::date),
    periods AS (SELECT ${revenue}::text AS month, ${quarter}::text AS quarter,
      (SELECT max(h.date) FROM chips h JOIN tracked USING (stock_id)
       WHERE h.major_holder_pct BETWEEN 0 AND 100 AND h.date <= ${today}::date) AS holder_day,
      (SELECT max(day) FROM pledged) AS pledge_day,
      (SELECT max(report_month) FROM pledged WHERE day=(SELECT max(day) FROM pledged)) AS pledge_month)
    SELECT latest.day, periods.month, periods.quarter, count(t.stock_id)::int AS total,
           periods.holder_day, periods.pledge_day, to_char(periods.pledge_month,'YYYY-MM') AS pledge_month,
           count(*) FILTER (WHERE h.major_holder_pct BETWEEN 0 AND 100)::int AS holders,
           count(s.stock_id)::int AS pledges,
           max(s.day) FILTER (WHERE s.market='twse') AS pledge_twse,
           max(s.day) FILTER (WHERE s.market='tpex') AS pledge_tpex,
           count(*) FILTER (WHERE p.low > 0 AND p.open BETWEEN p.low AND p.high AND p.close BETWEEN p.low AND p.high
             AND p.volume > 0 AND p.turnover > 0)::int AS prices,
           count(o.stock_id)::int AS odd_lots,
           count(*) FILTER (WHERE v.pb IS NOT NULL AND v.dividend_yield IS NOT NULL)::int AS valuations,
           count(*) FILTER (WHERE c.foreign_net IS NOT NULL AND c.trust_net IS NOT NULL
             AND c.dealer_net IS NOT NULL)::int AS institutional,
           count(*) FILTER (WHERE c.foreign_holding_pct BETWEEN 0 AND 100)::int AS holding,
           count(*) FILTER (WHERE c.margin_balance IS NOT NULL AND c.short_balance IS NOT NULL)::int AS margin,
           count(c.sbl_balance)::int AS sbl,
           count(m.metrics->>'revenue')::int AS revenue,
           count(q.stock_id) FILTER (WHERE q.metrics->>'EPS' IS NOT NULL AND q.metrics->>'TotalAssets' IS NOT NULL
             AND COALESCE(q.metrics->>'IncomeAfterTaxes',q.metrics->>'IncomeAfterTax') IS NOT NULL)::int AS reports,
           (SELECT jsonb_build_object('companies', count(DISTINCT e.stock_id), 'next', min(e.date),
                      'through', ${today}::date + 20)
            FROM events e JOIN tracked USING (stock_id)
            WHERE e.event_type='法說會' AND e.source IN ('mops_conference_twse','mops_conference_tpex')
              AND e.date BETWEEN ${today}::date AND ${today}::date + 20) AS conferences,
           (SELECT jsonb_object_agg(series, last_day) FROM
             (SELECT series, max(date) AS last_day FROM market_series
              WHERE series IN ('sox','tsm_adr','usd_twd','foreign_tx_oi','etf_0050','taiex')
                AND date <= ${today}::date GROUP BY series) y) AS series
    FROM latest CROSS JOIN periods LEFT JOIN tracked t ON true
    LEFT JOIN daily_prices p ON p.stock_id=t.stock_id AND p.date=latest.day
    LEFT JOIN odd_lot_prices o ON o.stock_id=t.stock_id AND o.date=latest.day
    LEFT JOIN valuations v ON v.stock_id=t.stock_id AND v.date=latest.day
    LEFT JOIN chips c ON c.stock_id=t.stock_id AND c.date=latest.day
    LEFT JOIN chips h ON h.stock_id=t.stock_id AND h.date=periods.holder_day
    LEFT JOIN pledged s ON s.stock_id=t.stock_id
      AND (s.day=periods.pledge_day OR s.report_month=periods.pledge_month)
    LEFT JOIN financials m ON m.stock_id=t.stock_id AND m.period_type='month' AND m.period=periods.month
      AND m.published_date <= ${today}::date
    LEFT JOIN financials q ON q.stock_id=t.stock_id AND q.period_type='quarter' AND q.period=periods.quarter
      AND q.published_date <= ${today}::date
    GROUP BY latest.day, periods.month, periods.quarter, periods.holder_day, periods.pledge_day, periods.pledge_month`;
  const stocks = [
    ["收盤行情", "prices"], ["盤中零股日報", "odd_lots"], ["估值", "valuations"], ["三大法人", "institutional"],
    ["外資持股", "holding"], ["融資融券", "margin"], ["借券賣出", "sbl"],
    ["月營收", "revenue"], ["季報 EPS、資產與淨利", "reports"],
  ].map(([name, key]) => ({
    name, period: (key === "revenue" ? row.month : key === "reports" ? row.quarter : row.day) as string | null,
    available: Number(row[key]), total: Number(row.total),
  }));
  // 董監質押按資料月份合計，上市與上櫃可能在不同日期出表。
  const pledge = {
    month: row.pledge_month as string | null,
    twse: row.pledge_twse as string | null,
    tpex: row.pledge_tpex as string | null,
  };
  const ownership = [
    ["集保大戶持股", "holders", "holder_day"], ["董監質押比", "pledges", "pledge_day"],
  ].map(([name, key, day]) => ({
    name, period: (key === "pledges" ? pledge.month ?? row[day] : row[day]) as string | null,
    available: Number(row[key]), total: Number(row.total),
  }));
  const markets = [
    ["加權指數", "taiex", "證交所"], ["0050", "etf_0050", "證交所"], ["外資台指期淨未平倉", "foreign_tx_oi", "期交所"],
    ["美元即期中價", "usd_twd", "臺灣銀行"], ["費城半導體指數", "sox", "Nasdaq"], ["台積電 ADR", "tsm_adr", "Nasdaq"],
  ].map(([name, key, primary]) => ({ name, primary, date: (row.series?.[key] ?? null) as string | null }));
  const conferences = row.conferences as { companies: number; next: string | null; through: string };
  return { stocks, ownership, pledge, markets, conferences };
}

export async function lastHeartbeat(job: string) {
  const rows = await db()`SELECT max(started_at) AS t FROM job_logs WHERE job = ${job} AND status = 'heartbeat'`;
  return rows[0]?.t as Date | null;
}

// ---------- MCP 用查詢 ----------

/** 以代號前綴或名稱關鍵字搜尋股票清單。 */
export async function searchStocks(q: string, limit = 20) {
  const text = q.trim();
  const like = `%${text.replace(/[\\%_]/g, (c) => `\\${c}`)}%`;
  return await db()`
    SELECT s.stock_id, s.name, s.market, s.industry, s.status,
      EXISTS (SELECT 1 FROM watchlist w WHERE w.stock_id = s.stock_id) AS in_watchlist
    FROM stocks s
    WHERE s.stock_id = ${text.toUpperCase()} OR s.stock_id LIKE ${`${text.toUpperCase()}%`} OR s.name LIKE ${like}
    ORDER BY (s.stock_id = ${text.toUpperCase()}) DESC, (s.name = ${text}) DESC, s.stock_id
    LIMIT ${limit}`;
}

export async function tradesRecent(limit = 30) {
  return await db()`
    SELECT trade_id, stock_id, date, side, price, shares, fee, tax, note
    FROM trades ORDER BY date DESC, trade_id DESC LIMIT ${limit}`;
}

// ---------- 每日盤勢總結與隔日操作計畫（engine/summary，資料表 daily_summaries） ----------

export type SummaryReason = { key: string; text: string; tone: "neg" | "pos" | "info"; weight: number };
export type Level = { label: string; value: number; distance: number; pct: number };
export type HoldingAction = {
  stock_id: string;
  name: string | null;
  close: number | null;
  gain: number | null;
  stop_loss: number | null;
  shares: number | null;
  level: "sell" | "watch" | "hold";
  action: string;
  reason?: string;
  stop_distance?: number;
};
export type EntryCandidate = {
  kind: "buy" | "setup" | "watch";
  stock_id: string;
  name: string | null;
  action: string;
  entry_low?: number | null;
  entry_high?: number | null;
  stop_loss?: number | null;
  take_profit?: number | null;
  trigger_price?: number | null;
  lots?: number;
  odd_shares?: number;
  horizon?: string;
  blocked_by?: string[];
};
export type SummaryPlan = {
  posture: { tone: "bullish" | "neutral" | "bearish"; title: string; text: string };
  levels: { resistance: Level[]; support: Level[] };
  scenarios: { case: string; when: string; action: string }[];
  holdings: HoldingAction[];
  entries: EntryCandidate[];
  events: string[];
  watch: string[];
};
type SeriesChange = { value: number; prev: number; change: number; pct: number | null; date: string };
type Mover = { stock_id: string; name: string | null; points: number; pct: number };
export type SummaryFacts = {
  date: string;
  headline?: string;
  index: {
    close: number; prev_close: number; change: number; pct: number; prev_date: string;
    open?: number; high?: number; low?: number; gap_pct?: number; range?: number; range_pct?: number;
    close_location?: number; pattern: string; pattern_label: string; intraday_flip?: string; close_zone?: string;
  } | null;
  ma?: { days: number; value: number; above: boolean; gap: number; crossed?: string; touched?: string }[];
  prior_run?: { days: number; pct: number; points: number } | null;
  breadth?: { advancers: number; decliners: number; unchanged: number; limit_up: number; limit_down: number; total: number } | null;
  turnover?: { value: number; avg: number | null; ratio: number | null; avg_days: number; source?: "twse" | "stocks" } | null;
  flows?: {
    foreign: number; trust: number; dealer: number; total: number;
    foreign_streak: number; trust_streak: number; dealer_streak: number; source?: "twse" | "estimated";
  } | null;
  foreign_top?: { buy: { stock_id: string; name: string; value: number }[]; sell: { stock_id: string; name: string; value: number }[] };
  contributors?: { estimated_change: number; drags: Mover[]; boosts: Mover[] } | null;
  groups?: { strong: { name: string; pct: number }[]; weak: { name: string; pct: number }[]; count: number };
  overnight?: { sox?: SeriesChange; tsm_adr?: SeriesChange; usd_twd?: SeriesChange; foreign_tx_oi?: SeriesChange };
  news?: SummaryNews[];
  news_after_close?: SummaryNews[];
};
type SummaryNews = {
  title: string; source: string; url: string | null; scope: string; topic: string | null;
  published_at: string; is_major_negative: boolean;
};
export type DailySummary = {
  date: string;
  facts: SummaryFacts;
  reasons: SummaryReason[];
  plan: SummaryPlan;
  narrative: string | null;
  generated_by: string | null;
  updated_at: Date;
};

/** 網站比排程先部署：daily_summaries 由下一次排程的 migrate 建立，建立前查詢視為沒有資料。 */
function missingTable(e: unknown): boolean {
  return (e as { code?: string })?.code === "42P01";
}

export async function dailySummary(date: string): Promise<DailySummary | null> {
  try {
    const rows = await db()`
      SELECT date, facts, reasons, plan, narrative, generated_by, updated_at FROM verified_daily_summaries WHERE date = ${date}`;
    return rows.length ? (rows[0] as unknown as DailySummary) : null;
  } catch (e) {
    if (missingTable(e)) return null;
    throw e;
  }
}

/** 有總結的日期（新到舊），頁面上一日／下一日切換用。 */
export async function summaryDates(limit = 60): Promise<string[]> {
  try {
    const rows = await db()`SELECT date FROM daily_summaries ORDER BY date DESC LIMIT ${limit}`;
    return rows.map((r) => r.date as string);
  } catch (e) {
    if (missingTable(e)) return [];
    throw e;
  }
}
