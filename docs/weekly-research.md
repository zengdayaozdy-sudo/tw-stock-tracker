# 每週回測與台股資料來源

## 回測怎麼跑

Make 觸發「每週維護」且 main 執行成功後，GitHub Actions 會啟動「每週回測與向前驗證」。也能在 [Actions](https://github.com/zengdayaozdy-sudo/tw-stock-tracker/actions/workflows/research.yml) 手動啟動。排程獨立執行，只讀 Neon，不抓外部行情、不變更正式評分或交易參數。

本機設定好 DATABASE_URL 後執行以下指令。

```bash
python -m engine.backtest.weekly
```

報告位於 `reports/weekly.md`，逐組統計位於 `reports/weekly.json`。雲端以 `weekly-research` 產物保存 30 天。公開儲存庫的產物可能被下載，報告只含模擬彙總，不附股票代號、個人持倉、逐筆明細、資料庫連線或原始資料。

- 自選股使用同一份日曆和逐日訊號。回測依公布日更新基本面資料，查詢跨越公布日也會重算。估值基準和指標有效期間每天判斷。入選分數只允許提高，下調、換權重或更改進場條件須用原本的 `tune` 重新產生計畫。
- `config/tune.yaml` 的 weekly.grid 交叉測試入選與出場分數、單檔資金上限、移動停利和保本停損。先比最大回撤與交易筆數，再比年化報酬。符合門檻的組合、現行設定和單獨調整部位上限的組合再跑高滑價測試。單檔上限另列 6%、8%、10%、12% 對照，固定持股檔數和其餘參數。
- 向前驗證從調參期的前半段開始。每段用截至前一交易日的累積淨值與已平倉筆數挑選，接下來一段由現金起算，對照現行規則。沒有合格者就用現行規則。驗證的是原滑價選參方法，雙重合格組另列。
- 選參後另外做分季壓力測試。以現行規則、兩種滑價均合格的最高年化組及僅降低單檔上限至網格最小值的組合為對照，略過重複與不存在的組合。從每季第一個可用交易日以現金起算四季，排除未結束的季度與缺月區間。一般和高滑價以外，另測 `weekly.rolling_extra_slippage`。報告列出一年期報酬中位數、最低報酬、最深回撤與超過回撤目標的期數。逐期起迄日和交易筆數見 JSON 的 `stability[].windows`。各期重疊，不能當作獨立樣本或用來估計未來超標機率，亦不影響參數排名。
- 每週依最新加權指數日期往前保留 12 個月，不反覆使用保留期選參。若要改正式設定，先看新資料的表現。過去已查閱的期間只能當歷史對照。
- 淨值按每日收盤估算。交易日缺價或零量時不成交，當天的限價買單失效，賣單等恢復交易。同日未成交的買單先依限價預留族群額度。跳空、盤中成交順序及流動性可能造成實際結果偏離。
- 上市櫃模型從資料庫記錄的上市或上櫃日開始使用股價、量能、估值與籌碼，並排除下市當日以後的資料。興櫃行情仍保留在資料庫。轉板公司若只有最近一次掛牌日，轉板以前的紀錄也不會納入。
- 每週報告與單次回測會標記回測輸入指紋。指紋比對的是期間、現行參數、交易日、模型讀到的歷史數值、族群、股數與比較基準。就算筆數相同，修正借券或季報數值也能辨別。比對兩次測試仍須確認程式版本和調參範圍。

## 免費台股資料的替換範圍

以下資料無須申請行情 API 金鑰。官方網站上的 JSON、CSV、HTML 或 iXBRL 檔案都可能改版，未提供無限流量或服務可用性保證。來源設定在 `config/sources.yaml`。

| 資料 | 主要來源 | 核對及缺漏處理 |
|---|---|---|
| 交易日、行情、估值、三大法人、融資券、借券 | [證交所](https://openapi.twse.com.tw/) 與 [櫃買中心](https://www.tpex.org.tw/openapi/) | 歷史整批日報按市場及日期下載。成交量、法人及借券用股，融資融券用張。[上市](https://www.twse.com.tw/zh/trading/margin/twt93u.html)與[上櫃借券](https://www.tpex.org.tw/zh-tw/mainboard/trading/margin-trading/sbl.html)依前日餘額、賣出、還券與調整數核對。 |
| 外資持股比例 | [上市統計](https://www.twse.com.tw/zh/trading/foreign/mi-qfiis.html) 及 [上櫃排行](https://www.tpex.org.tw/zh-tw/mainboard/trading/major-institutional/stock-ocfi.html) | 每日修補最近十個日曆日，核對實際交易日及 0–100% 範圍。 |
| 月營收 | [上市彙總](https://data.gov.tw/dataset/18420)、[上櫃彙總](https://data.gov.tw/dataset/56510) 與[公開資訊觀測站](https://mops.twse.com.tw/) | 當期彙總採出表日和次月 10 日較晚者。歷史按市場及年月讀取國內外公司分表，金額從仟元轉為元。 |
| 季報 | [公開資訊觀測站 iXBRL](https://academy.twse.com.tw/page/library/tips/6.html) | 逐公司核對年、季、科目、期間及單位。先查合併，無申報才查個別。第四季損益以全年減前三季累計，EPS 也採差額估算，股本變動或四捨五入可能造成差異。資產負債表直接取期末值。 |
| 公司行動、0050 | [上市每日行情](https://www.twse.com.tw/zh/trading/historical/stock-day.html)、[ETF 分割](https://www.twse.com.tw/zh/announcement/split/twtcau.html)及[櫃買除權息](https://www.tpex.org.tw/zh-tw/announce/market/ex/cal.html) | 依當日公告的前收盤與參考價還原除權息、分割和減資。0050 收盤按月查詢，[2025 年 6 月分割停牌期](https://www.twse.com.tw/staticFiles/news/news/tsecnews/8a8216d696b406fc0196ce27c2e90063.pdf)保留空白並略過缺漏警告。 |
| 外資台指期淨未平倉 | [期交所 OpenAPI](https://openapi.taifex.com.tw/) | 僅取臺股期貨的外資及陸資，核對多方減空方。漏抓時使用[公開歷史彙整](https://github.com/optoptoptopt/taiwan-futures-daily)，至少要有一天和已知資料重疊，重疊值須全部一致。 |
| 美元兌台幣 | [臺灣銀行歷史牌告](https://rate.bot.com.tw/xrt/history) | 取美元即期買賣中價。任一側缺值就略過。 |
| 費半與台積電 ADR | [Nasdaq SOX](https://www.nasdaq.com/market-activity/index/sox/historical)、[Nasdaq TSM](https://www.nasdaq.com/market-activity/stocks/tsm/historical) | [Yahoo Finance](https://finance.yahoo.com/quote/TSM/history/) 為備援，費半另有 [FRED](https://fred.stlouisfed.org/series/NASDAQSOX)。按紐約交易日記錄原始收盤價，台股燈號只使用當日以前的美股資料。 |
| 股權分散與盤中報價 | [集保](https://www.tdcc.com.tw/) 與[證交所 MIS](https://mis.twse.com.tw/) | 集保每週累積。盤中停損只採用當天監控時段內有時間戳記的正價報價，預留一分鐘供請求來回及時鐘差。報價仍可能延遲，略過的筆數記在心跳紀錄的 `ignored_quotes`。 |

### 歷史回補與限制

- 新增自選股即使有足夠的股價歷史，仍會檢查是否缺少較早的營收與季報。由每日主流程的 `backfill-new` 逐批處理，手動 `backfill --years 5` 可執行更長時間。兩者的進度分別存在 `settings`，每次依相同清單與年數接續。先抓近期財報、籌碼、年線，再補其餘歷史。網站「系統狀態」可看涵蓋檔數、回補待辦與市場指標日期。
- 交易所、台銀與公開資訊觀測站均有請求間隔。股價或籌碼停止公布，或欄位無法確認時，保留缺值及警告。已存的歷史觀測不因切換來源被替換。
- 每次收盤更新會檢查前十個日曆日的成交價量、股價淨值比及殖利率、三大法人和融資融券。外資持股與借券也會查當天。各項按交易日和市場查整批日報，只補空欄。無成交不補價，不把缺少本益比視為零。日報中斷時保留缺口，下一次在檢查範圍內重試。超過範圍可透過歷史回補處理。
- 近期補抓與多年歷史回補都會逐欄檢查開高低收、成交股數和金額，以及股價淨值比與殖利率。補行情前確認數字為正且開盤與收盤均落在當日高低範圍內。同一筆行情或估值的新舊非空欄位若互相矛盾，略過該筆並記錄警告。已公布的零殖利率照常採計，只有本益比空白時不重複下載估值。
- 台銀按月下載限最近三年，期交所 OpenAPI 只有最近一日，備援歷史從 2026-05-25 起。現有資料庫有更早的觀測，重建資料庫時須保留[匯出與還原備份](runbook.md#8-備份與資料)。不可將其他匯率口徑混入即期中價。
- 歷史營收與季報可能包含重編。原始申報時間不可得時，月報採次月 10 日，季報沿用系統可用日 5/15、8/14、11/14 及次年 3/31，遇實際延遲申報仍可能有偏差。不同產業欠缺相同科目時留空。股東權益報酬率需要連續四季稅後淨利，金融業歷史資料的 `IncomeAfterTax` 和 `IncomeAfterTaxes` 視為同一科目。
- Finnhub 另提供國際新聞與美股財報行事曆，使用原有的選用設定，與這批台股資料無關。
