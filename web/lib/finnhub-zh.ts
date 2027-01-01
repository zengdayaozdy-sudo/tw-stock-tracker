import "server-only";
import { join } from "node:path";
import { Converter } from "opencc-js/cn2t";

// 僅翻譯公開的新聞標題。代號對照、持股、分數和 API 金鑰不傳給翻譯模型。
const cache = new Map<string, string>();
const sources = new Map(Object.entries({
  Reuters: "路透社", Bloomberg: "彭博社", Yahoo: "雅虎財經", "Yahoo Finance": "雅虎財經",
  "The Wall Street Journal": "華爾街日報", "SeekingAlpha": "尋求阿爾法", "MarketWatch": "市場觀察",
  "Associated Press": "美聯社", "Financial Times": "金融時報", "The Motley Fool": "傻瓜投資網",
}));
const names = new Map(Object.entries({
  TSM: "台積電", UMC: "聯電", ASX: "日月光投控", NVDA: "輝達", AMD: "超微", AAPL: "蘋果", MU: "美光",
  AVGO: "博通", MSFT: "微軟", GOOG: "谷歌母公司", GOOGL: "谷歌母公司", AMZN: "亞馬遜", TSLA: "特斯拉",
  INTC: "英特爾", QCOM: "高通", NFLX: "網飛", JPM: "摩根大通", WMT: "沃爾瑪", COST: "好市多",
  ADBE: "奧多比", ORCL: "甲骨文", IBM: "國際商業機器", BAC: "美國銀行", GS: "高盛", MS: "摩根士丹利",
  NKE: "耐吉", SBUX: "星巴克", KO: "可口可樂", PEP: "百事", DAL: "達美航空", UNH: "聯合健康",
}));

export function describeEarnings(item: {symbol: string; date: string; session: string; epsEstimate?: number | null; epsActual?: number | null}) {
  const company = names.get(item.symbol);
  const label = company ? `${company}（${item.symbol}）` : item.symbol;
  const when = item.session === "未定" ? "時段未定" : item.session;
  const estimate = item.epsEstimate == null ? "尚無每股盈餘預估" : `每股盈餘預估 ${item.epsEstimate}`;
  const outcome = item.epsActual == null ? "尚無實際值" : `實際 ${item.epsActual}`;
  return { ...item, label, summary: `${label} 美東 ${item.date}（${when}）公布財報，${estimate}，${outcome}。` };
}

const toTraditional = Converter({ from: "cn", to: "twp" });
function localize(text: string) {
  return toTraditional(text).trim()
    .replace(/英偉達|英維達|輝達公司|\bNvidia\b/gi, "輝達")
    .replace(/臺灣半導體製造公司|臺灣積體電路製造公司|\bTSMC\b/gi, "台積電")
    .replace(/\bBroadcom\b/gi, "博通").replace(/\bMicron\b/gi, "美光")
    .replaceAll("業績指引", "財測").replaceAll("美聯儲", "聯準會").replaceAll("人工智慧晶片", "AI 晶片")
    .replaceAll("納斯達克", "那斯達克").replaceAll("標普500", "標普 500")
    .replace(/([市股前後盤])高開/g, "$1開高").replace(/([市股前後盤])低開/g, "$1開低")
    .replace(/(輝達|博通|美光|台積電) +(?=\p{Script=Han})/gu, "$1")
    .replaceAll("通貨膨脹", "通膨").replace(/, *(?=[\u3400-\u9fff])/g, "，");
}

async function loadTranslator() {
  const { env, pipeline } = await import("@huggingface/transformers");
  env.localModelPath = join(process.cwd(), ".translation");
  env.allowRemoteModels = false;
  env.useFSCache = false;
  return pipeline("translation", "Xenova/opus-mt-en-zh", {
    dtype: "q8", device: "cpu", local_files_only: true,
    session_options: { intraOpNumThreads: 2, interOpNumThreads: 1 },
  });
}
let translator: ReturnType<typeof loadTranslator> | undefined;

let retryAt = 0;
const inFlight = new Map<string, Promise<void>>();

function usable(text: unknown): text is string {
  return typeof text === "string" && text.length <= 400 && /\p{Script=Han}/u.test(text)
    && !/https?:|[<>\n]|(.{1,20})\1{3,}/iu.test(text);
}

async function online(title: string) {
  if (Date.now() < retryAt || Buffer.byteLength(title) > 500) return;
  try {
    const query = new URLSearchParams({ q: title, langpair: "en|zh-TW" });
    const response = await fetch(`https://api.mymemory.translated.net/get?${query}`, {
      redirect: "error", next: { revalidate: 86400 }, signal: AbortSignal.timeout(4000),
    });
    if (response.status === 429) retryAt = Date.now() + 60 * 60_000;
    if (!response.ok) return;
    const body = await response.json();
    if (body?.quotaFinished || Number(body?.responseStatus) === 429) retryAt = Date.now() + 60 * 60_000;
    if (Number(body?.responseStatus) === 200) return body?.responseData?.translatedText;
  } catch {
    retryAt = Date.now() + 60_000;
  }
}

async function translate(title: string) {
  const clean = title.replace(/ by (Reuters|Investing\.com|Bloomberg)$/i, "").trim();
  let result = await online(clean);
  if (!usable(result)) {
    const model = await (translator ??= loadTranslator().catch(error => {
      translator = undefined;
      throw error;
    }));
    // Marian 批次解碼會在短標題後重複輸出填補字元，改為逐則推論。
    const input = clean
      .replace(/\b(raises?|cuts?|lifts?|lowers?|boosts?) (its )?guidance\b/gi, "$1 $2earnings forecast")
      .replace(/\bAI chips?\b/g, "artificial intelligence chips")
      .replace(/\bTSMC\b/g, "Taiwan Semiconductor Manufacturing Company");
    const output = await model(input, {
      max_new_tokens: 85, num_beams: 1, no_repeat_ngram_size: 4,
    } as Parameters<typeof model>[1]);
    result = output.flat()[0]?.translation_text;
  }
  if (!usable(result)) return;
  if (cache.size >= 500) cache.delete(cache.keys().next().value!);
  cache.set(title, localize(result));
}

function ensureTranslation(title: string) {
  if (cache.has(title)) return;
  let pending = inFlight.get(title);
  if (!pending) {
    pending = translate(title).catch(() => {
      console.warn("新聞翻譯暫時無法使用");
    }).finally(() => inFlight.delete(title));
    inFlight.set(title, pending);
  }
  return pending;
}

export async function chineseNews<T extends { headline: string; source: string }>(items: T[]) {
  const missing = Array.from(new Set(items.map(i => i.headline)))
    .filter(t => !cache.has(t) && !/\p{Script=Han}/u.test(t) && t.length <= 600);
  for (let i = 0; i < missing.length; i += 5) {
    await Promise.all(missing.slice(i, i + 5).map(ensureTranslation));
  }
  return items.map(item => {
    const zh = cache.get(item.headline) ?? (/\p{Script=Han}/u.test(item.headline) ? localize(item.headline) : null);
    return {
      ...item, source: sources.get(item.source) ?? item.source,
      headline: zh ?? "中文翻譯暫時無法取得，點閱原文", translated: !!zh,
    };
  });
}
