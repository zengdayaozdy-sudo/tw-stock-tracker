import { afterEach, expect, it, vi } from "vitest";
import { chineseNews, describeEarnings } from "./finnhub-zh";

vi.mock("server-only", () => ({}));
vi.mock("@vercel/oidc", () => ({ getVercelOidcToken: async () => "test-only" }));
afterEach(() => vi.unstubAllGlobals());

it("只送標題給翻譯服務，同標題快取，避免送出持股或金鑰", async () => {
  const mock = vi.fn().mockResolvedValueOnce(Response.json({
    choices: [{ message: { content: JSON.stringify({ 0: "輝達調高財測" }) } }],
  }));
  vi.stubGlobal("fetch", mock);
  const input = [{ headline: "Nvidia raises forecast", source: "Reuters", url: "https://example.org", holding: 100 }];
  const translated = await chineseNews(input);
  expect(translated[0]).toMatchObject({ headline: "輝達調高財測", source: "路透社", translated: true });
  expect(await chineseNews(input)).toEqual(translated);
  expect(mock).toHaveBeenCalledOnce();
  const body = JSON.parse(mock.mock.calls[0][1].body);
  expect(JSON.parse(body.messages[1].content)).toEqual({ 0: input[0].headline });
});

it("缺少譯文時提示點閱原文，不錯配標題", async () => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(new Response("", { status: 429 })));
  const [item] = await chineseNews([{ headline: "Apple wins contract", source: "Bloomberg" }]);
  expect(item.translated).toBe(false);
  expect(item.headline).toContain("點閱原文");
});

it("財報中文說明保留零值與美東日期，不將缺值當作零", () => {
  const result = describeEarnings({ symbol: "TSM", date: "2027-01-12", session: "未定", epsEstimate: 0 });
  expect(result.summary).toBe("台積電（TSM） 美東 2027-01-12（時段未定）公布財報，每股盈餘預估 0，尚無實際值。");
});
