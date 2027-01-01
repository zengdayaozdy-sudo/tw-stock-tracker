import { afterEach, expect, it, vi } from "vitest";
import { chineseNews, describeEarnings } from "./finnhub-zh";

vi.mock("server-only", () => ({}));
const model = vi.hoisted(() => vi.fn());
vi.mock("@huggingface/transformers", () => ({ env: {}, pipeline: async () => model }));
afterEach(() => { vi.clearAllMocks(); });

it("只翻譯公開標題，採用台灣繁中用語，同標題快取", async () => {
  model.mockResolvedValueOnce([{ translation_text: "英伟达调高财测" }]);
  const input = [{ headline: "Nvidia raises forecast", source: "Reuters", url: "https://example.org", holding: 100 }];
  const translated = await chineseNews(input);
  expect(translated[0]).toMatchObject({ headline: "輝達調高財測", source: "路透社", translated: true });
  expect(await chineseNews(input)).toEqual(translated);
  expect(model).toHaveBeenCalledOnce();
  expect(model.mock.calls[0][0]).toEqual([input[0].headline]);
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
