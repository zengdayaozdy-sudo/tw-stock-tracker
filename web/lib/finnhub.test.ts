import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { earningsCalendar, marketNews } from "./finnhub";

vi.mock("server-only", () => ({}));

const fetchMock = vi.fn();
const article = { headline: "市場消息", source: "來源", url: "https://example.org/a", datetime: 1700000000 };

beforeEach(() => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date("2026-03-08T04:30:00Z"));
  vi.stubEnv("FINNHUB_API_KEY", "test-key");
  vi.stubGlobal("fetch", fetchMock.mockReset());
});
afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

describe("Finnhub 伺服器查詢", () => {
  it("未設定金鑰不連線", async () => {
    vi.stubEnv("FINNHUB_API_KEY", " ");
    expect(await marketNews()).toMatchObject({ ok: false });
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("以標頭驗證、依時間排序、排除重複或危險連結，並合併同時的查詢", async () => {
    fetchMock.mockResolvedValueOnce(Response.json([
      article, { ...article, datetime: 1700000015 }, { ...article, url: "javascript:alert(1)" },
      { ...article, url: "https://example.org/b" },
    ]));
    const [news, second] = await Promise.all([marketNews(), marketNews()]);
    expect(second).toEqual(news);
    expect(fetchMock).toHaveBeenCalledOnce();
    expect(fetchMock).toHaveBeenCalledWith("https://finnhub.io/api/v1/news?category=general",
      expect.objectContaining({ headers: { "X-Finnhub-Token": "test-key" }, redirect: "error" }));
    expect(news).toMatchObject({ ok: true, data: [
      { published_at: "2023-11-14T22:13:35.000Z" }, { url: "https://example.org/b" },
    ] });
    vi.advanceTimersByTime(300001);
    fetchMock.mockResolvedValueOnce(Response.json([]));
    expect(await marketNews()).toEqual({ ok: true, data: [] });
  });

  it("美東日期跨夏令時間取 7 天，保留零值、空值及未定時段", async () => {
    fetchMock.mockResolvedValueOnce(Response.json({ earningsCalendar: [
      { date: "2026-03-13", symbol: "TSM", hour: null, epsEstimate: null },
      { date: "2026-03-07", symbol: "TSM", hour: "bmo", epsActual: 0 },
      { date: "2026-03-14", symbol: "TSM" },
      { date: "2026-03-08", symbol: "AAPL", hour: "amc" },
    ] }));
    expect(await earningsCalendar("TSM")).toMatchObject({
      ok: true, from: "2026-03-07", to: "2026-03-13", data: [
        { date: "2026-03-07", session: "盤前", epsActual: 0 },
        { date: "2026-03-13", session: "未定", epsEstimate: null },
      ],
    });
    expect(fetchMock.mock.calls[0][0]).toContain("calendar/earnings?from=2026-03-07&to=2026-03-13&symbol=TSM");
  });

  it("逾時和回應異常不洩漏上游內容", async () => {
    fetchMock.mockRejectedValueOnce(new DOMException("test-key", "TimeoutError"))
      .mockResolvedValueOnce(Response.json({ error: "test-key" }));
    for (let i = 0; i < 2; i++) {
      const result = await marketNews("TSM");
      expect(result.ok).toBe(false);
      expect(JSON.stringify(result)).not.toContain("test-key");
    }
  });

  it.each([401, 403, 500])("HTTP %i 回傳安全的錯誤訊息", async (status) => {
    fetchMock.mockResolvedValueOnce(new Response("test-key", { status }));
    const result = await marketNews("MSFT");
    expect(result.ok).toBe(false);
    expect(JSON.stringify(result)).not.toContain("test-key");
  });

  it("超過額度後暫停新查詢一分鐘", async () => {
    fetchMock.mockResolvedValueOnce(new Response("", { status: 429 }));
    expect(await marketNews("AMD")).toMatchObject({ ok: false });
    expect(await earningsCalendar("AMD")).toMatchObject({ ok: false });
    expect(fetchMock).toHaveBeenCalledOnce();
    vi.advanceTimersByTime(60001);
    fetchMock.mockResolvedValueOnce(Response.json({ earningsCalendar: [] }));
    expect(await earningsCalendar("AMD")).toMatchObject({ ok: true, data: [] });
  });
});
