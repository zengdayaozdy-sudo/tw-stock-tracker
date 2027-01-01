import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { chineseNews, describeEarnings } from "./finnhub-zh";

vi.mock("server-only", () => ({}));
const model = vi.hoisted(() => vi.fn());
vi.mock("@huggingface/transformers", () => ({ env: {}, pipeline: async () => model }));
const lookup = vi.fn();
beforeEach(() => {
  lookup.mockImplementation(async () => new Response(null, { status: 503 }));
  vi.stubGlobal("fetch", lookup);
});
afterEach(() => { vi.clearAllMocks(); vi.unstubAllGlobals(); });

it("僅傳送公開標題，合併重複查詢，優先採用繁中譯文", async () => {
  lookup.mockResolvedValueOnce(Response.json({ responseStatus: 200, responseData: { translatedText: "Nvidia 上調業績指引" } }));
  const input = [{ headline: "Nvidia raises guidance By Reuters", source: "Reuters", holding: 100 }];
  const [first, second] = await Promise.all([chineseNews(input), chineseNews(input)]);
  expect(first[0].headline).toBe("輝達上調財測");
  expect(first).toEqual(second);
  expect(lookup).toHaveBeenCalledOnce();
  expect(Object.fromEntries(new URL(lookup.mock.calls[0][0]).searchParams)).toEqual({ q: "Nvidia raises guidance", langpair: "en|zh-TW" });
  expect(lookup.mock.calls[0][1].headers).toBeUndefined();
  expect(model).not.toHaveBeenCalled();
});

it("只翻譯公開標題，採用台灣繁中用語，同標題快取", async () => {
  model.mockResolvedValueOnce([{ translation_text: "英伟达调高财测" }]);
  const input = [{ headline: "Nvidia raises forecast", source: "Reuters", url: "https://example.org", holding: 100 }];
  const translated = await chineseNews(input);
  expect(translated[0]).toMatchObject({ headline: "輝達調高財測", source: "路透社", translated: true });
  expect(await chineseNews(input)).toEqual(translated);
  expect(model).toHaveBeenCalledOnce();
  expect(model.mock.calls[0][0]).toEqual(input[0].headline);
});

it("缺少譯文時提示點閱原文，重試時不錯配標題", async () => {
  model.mockRejectedValueOnce(new Error()).mockResolvedValueOnce([{ translation_text: "苹果获得合约" }]);
  const input = [{ headline: "Apple wins contract", source: "Bloomberg" }];
  const [item] = await chineseNews(input);
  expect(item.translated).toBe(false);
  expect(item.headline).toContain("點閱原文");
  expect((await chineseNews(input))[0].headline).toBe("蘋果獲得合約");
});

it("財報中文說明保留零值與美東日期，不將缺值當作零", () => {
  const result = describeEarnings({ symbol: "TSM", date: "2027-01-12", session: "未定", epsEstimate: 0 });
  expect(result.summary).toBe("台積電（TSM） 美東 2027-01-12（時段未定）公布財報，每股盈餘預估 0，尚無實際值。");
});

it("額度用盡改用離線模型，捨棄明顯重複的錯誤譯文", async () => {
  lookup.mockResolvedValueOnce(new Response(null, { status: 429 }));
  model.mockResolvedValueOnce([{ translation_text: "晶片晶片晶片晶片晶片" }])
    .mockResolvedValueOnce([{ translation_text: "芯片需求增長" }]);
  const input = [{ headline: "Chip demand grows", source: "Reuters" }];
  expect((await chineseNews(input))[0].translated).toBe(false);
  expect((await chineseNews(input))[0].translated).toBe(true);
  expect(lookup).toHaveBeenCalledOnce();
});
