# 每週回測與台股資料來源

## 回測怎麼跑

Make 觸發「每週維護」且 main 執行成功後，GitHub Actions 會啟動「每週回測與向前驗證」。也能在 [Actions](https://github.com/zengdayaozdy-sudo/tw-stock-tracker/actions/workflows/research.yml) 手動啟動。排程獨立執行，只讀 Neon，不抓外部行情、不扣 FinMind 次數、不變更正式評分或交易參數。

本機設定好 DATABASE_URL 後執行以下指令。

```bash
python -m engine.backtest.weekly
```

報告位於 `reports/weekly.md`，逐組統計位於 `reports/weekly.json`。雲端以 `weekly-research` 產物保存 30 天。公開儲存庫的產物可能被下載，報告只含模擬彙總，不附股票代號、個人持倉、逐筆明細、資料庫連線或原始資料。

- 自選股使用同一份日曆和逐日訊號。入選分數只允許提高，下調、換權重或更改進場條件須用原本的 `tune` 重新產生計畫。
- `config/tune.yaml` 的 weekly.grid 交叉測試入選與出場分數、單檔資金上限、移動停利和保本停損。先比最大回撤與交易筆數，再比年化報酬。符合門檻的組合及現行設定再跑高滑價測試。
- 向前驗證從調參期的前半段開始。每段用截至前一交易日的累積淨值與已平倉筆數挑選，接下來一段由現金起算，對照現行規則。沒有合格者就用現行規則。驗證的是原滑價選參方法，雙重合格組另列。
- 每週依最新加權指數日期往前保留 12 個月，不反覆使用保留期選參。若要改正式設定，先看新資料的表現。過去已查閱的期間只能當歷史對照。
- 淨值按每日收盤估算。交易日缺價或零量時不成交，當天的限價買單失效，賣單等恢復交易。同日未成交的買單先依限價預留族群額度。跳空、盤中成交順序及流動性可能造成實際結果偏離。

## 免費台股資料的替換範圍

| 資料 | 每日優先來源 | 缺漏處理 |
|---|---|---|
| 行情、估值、法人、融資券、借券 | [證交所](https://openapi.twse.com.tw/) 與 [櫃買中心](https://www.tpex.org.tw/openapi/) | 沿用原本完整性檢查，多年回補仍由 FinMind 提供 |
| 月營收 | [上市彙總](https://data.gov.tw/dataset/18420) 及 [上櫃彙總](https://data.gov.tw/dataset/56510) | 只補最新一期，仟元換成元，公布日採出表日與次月 10 日較晚者。彙總表晚於個別公司公告，舊期缺漏或表尚未更新時逐檔查 FinMind |
| 每日外資持股比例 | [上市個股持股統計](https://www.twse.com.tw/zh/trading/foreign/mi-qfiis.html) 及 [上櫃個股持股排行](https://www.tpex.org.tw/zh-tw/mainboard/trading/major-institutional/stock-ocfi.html) | 只採當日資料，排除持股比率超出 0–100% 的列。歷史不足或週一發現近 10 天缺漏時由 FinMind 補齊 |
| 0050 收盤價 | [證交所個股日成交資訊](https://www.twse.com.tw/zh/trading/historical/stock-day.html) | 按月讀取缺少的交易日，另外用公司行動資料還原 |
| 外資台指期淨未平倉 | [期交所 OpenAPI](https://openapi.taifex.com.tw/) | 僅取臺股期貨外資及陸資，多方減空方須等於淨額。與 0050 相同，缺口超過 31 天、官方資料不全或日期不同，改用 FinMind |

以上官方介面實測不需金鑰。優先批次抓取並重用資料庫內的資料，沒有假設無限流量。證交所網站的 JSON 查詢介面可能異動。季報、除權息與分割減資參考價、歷史補檔、費半、台積電 ADR 及美元兌台幣即期中價仍依賴 FinMind。期交所的外幣參考匯率與目前的即期中價定義不同，沒有混接。[FinLab 免費版](https://finlab.finance/data) 的台股歷史截止於 2023 年底，無法涵蓋目前的完整期間。
