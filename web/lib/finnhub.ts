import "server-only";
import { z } from "zod";
import { chineseNews, describeEarnings } from "./finnhub-zh";

export const usSymbol = z.string().trim().toUpperCase().regex(/^[A-Z]{1,6}([.-][A-Z])?$/, "請輸入美股代號，例如 TSM、BRK.B");

const story = z.object({
  headline: z.string().trim().min(1),
  source: z.string().trim().min(1),
  datetime: z.int().positive().max(9_999_999_999),
  url: z.httpUrl(),
});
const release = z.object({
  date: z.iso.date(),
  symbol: z.string().trim().min(1),
  hour: z.string().nullish(),
  epsEstimate: z.number().nullish(),
  epsActual: z.number().nullish(),
  revenueEstimate: z.number().nullish(),
  revenueActual: z.number().nullish(),
});
const sessions = new Map([["bmo", "盤前"], ["dmh", "盤中"], ["amc", "盤後"]]);
type Result<T> = { ok: true; data: T } | { ok: false; error: string };

export function finnhubConfigured() {
  return !!process.env.FINNHUB_API_KEY?.trim();
}

// 財報以美東市場日期為準，先取得日期再做日曆日加減，避免夏令時間造成偏移。
function marketDate(offset = 0) {
  const today = new Intl.DateTimeFormat("sv-SE", { timeZone: "America/New_York" }).format(new Date());
  const date = new Date(today + "T00:00:00Z");
  date.setUTCDate(date.getUTCDate() + offset);
  return date.toISOString().slice(0, 10);
}

const limited = "Finnhub 已達查詢上限，請稍後再試";
let retryAt = 0;

async function request(path: string, key: string): Promise<Result<unknown[]>> {
  try {
    const response = await fetch(`https://finnhub.io/api/v1/${path}`, {
      headers: { "X-Finnhub-Token": key },
      cache: "no-store",
      redirect: "error",
      signal: AbortSignal.timeout(5000),
    });
    if (response.status === 429) {
      retryAt = Date.now() + 60_000;
      return { ok: false, error: limited };
    }
    if (response.status === 401) return { ok: false, error: "Finnhub 金鑰驗證失敗" };
    if (response.status === 403) return { ok: false, error: "Finnhub 未授權此資料" };
    if (!response.ok) return { ok: false, error: "Finnhub 暫時無法提供資料" };
    const body = await response.json();
    const data = path.startsWith("calendar/") ? body?.earningsCalendar : body;
    if (!Array.isArray(data)) return { ok: false, error: "Finnhub 回傳格式異常" };
    return { ok: true, data };
  } catch {
    // 不轉傳上游錯誤細節，以免帶出請求標頭或金鑰。
    return { ok: false, error: "Finnhub 連線失敗或回應異常" };
  }
}

// 僅在伺服器執行個體內重用請求，避免將帶金鑰的標頭寫進持久快取。
const cache = new Map<string, { expires: number; result: ReturnType<typeof request> }>();

async function load(path: string, minutes: number): Promise<Result<unknown[]>> {
  const key = process.env.FINNHUB_API_KEY?.trim();
  if (!key) return { ok: false, error: "尚未設定 FINNHUB_API_KEY" };
  const now = Date.now();
  const cached = cache.get(path);
  if (cached && cached.expires > now) return cached.result;
  if (now < retryAt) return { ok: false, error: limited };
  for (const [id, entry] of cache) if (entry.expires <= now) cache.delete(id);
  const result = request(path, key);
  if (cache.size < 32) cache.set(path, { expires: now + minutes * 60_000, result });
  const response = await result;
  if (!response.ok) cache.delete(path);
  return response;
}

export async function marketNews(symbol?: string, limit = 10) {
  const path = symbol
    ? `company-news?symbol=${encodeURIComponent(symbol)}&from=${marketDate(-6)}&to=${marketDate()}`
    : "news?category=general";
  const result = await load(path, 5);
  if (!result.ok) return result;
  const seen = new Set<string>();
  const data = result.data.flatMap((row) => {
    const parsed = story.safeParse(row);
    if (!parsed.success) return [];
    const { datetime, ...item } = parsed.data;
    return [{ ...item, published_at: new Date(datetime * 1000).toISOString() }];
  }).sort((a, b) => b.published_at.localeCompare(a.published_at)).filter(({ url }) => {
    if (seen.has(url)) return false;
    seen.add(url);
    return true;
  });
  if (result.data.length && !data.length) return { ok: false as const, error: "Finnhub 新聞格式異常" };
  return { ok: true as const, data: await chineseNews(data.slice(0, limit)) };
}

export async function earningsCalendar(symbol?: string, days = 7) {
  const from = marketDate();
  const to = marketDate(days - 1);
  const query = new URLSearchParams({ from, to });
  if (symbol) query.set("symbol", symbol);
  const result = await load(`calendar/earnings?${query}`, 30);
  if (!result.ok) return result;
  const data = result.data.flatMap((row) => {
    const parsed = release.safeParse(row);
    if (!parsed.success) return [];
    const { hour, ...item } = parsed.data;
    return [{ ...item, session: sessions.get(hour ?? "") ?? "未定" }];
  });
  if (result.data.length && !data.length) return { ok: false as const, error: "Finnhub 財報格式異常" };
  const events = data.filter((r) => r.date >= from && r.date <= to && (!symbol || symbol === r.symbol))
    .sort((a, b) => a.date.localeCompare(b.date) || a.symbol.localeCompare(b.symbol));
  return { ok: true as const, from, to, data: events.map(describeEarnings) };
}
