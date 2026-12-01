# 回測報告｜調參區間

期間 2023-01-03 至 2025-11-28｜免費模式｜期末資產 2,959,395 元

| 指標 | 策略 | 加權指數（價格指數） | 0050（含息還原） |
|---|---|---|---|
| 總報酬 | +195.9% | +94.2% | +145.3% |
| 年化報酬 | +45.3% | +25.7% | +36.2% |
| 最大回撤 | -23.1% | -28.7% | -27.5% |

| 交易統計 | |
|---|---|
| 交易次數 | 357（勝 142／敗 215） |
| 勝率 | 39.8% |
| 平均資金使用率 | 72% |
| 有持股的交易日 | 97% |
| 平均獲利 | +17.37% |
| 平均虧損 | -6.02% |
| 期望值（每筆） | +3.29% |
| 平均持有天數 | 19.9 |
| 期末未平倉 | 8 檔 |

出場原因：達停利目標 105、分數跌出門檻 36、移動停利 50、持有過久未上漲 30、停損 136

未下單：資金不足 0、張數為 0 4490、限價未成交 28

| 盤勢模式 | 交易 | 勝率 | 期望值 | 損益（元） |
|---|---|---|---|---|
| 一般 | 353 | 40% | +3.28% | 1,813,583 |
| 反彈單 | 4 | 50% | +3.95% | 14,269 |

| 進場條件 | 交易 | 勝率 | 期望值 | 損益（元） |
|---|---|---|---|---|
| above_ma60 | 45 | 31% | +1.34% | 4,667 |
| institutional_buy_streak | 215 | 39% | +3.15% | 883,998 |
| ma_golden_cross | 83 | 41% | +3.29% | 441,673 |
| oversold_reversal | 14 | 50% | +5.05% | 113,116 |
| rs_new_high | 8 | 62% | +6.67% | 95,129 |
| volume_breakout_20d | 170 | 40% | +3.84% | 1,078,358 |

盤勢模式天數：blocked 119、rebound_confirmed 3

參數覆寫：`scoring.weights.short.fundamental=0.15`、`scoring.weights.short.technical=0.5`、`scoring.weights.short.chips=0.35`、`scoring.indicators.fundamental.revenue_growth=0.22`、`scoring.indicators.fundamental.revenue_acceleration=0.1`、`scoring.indicators.fundamental.eps_growth=0.08`、`scoring.indicators.fundamental.earnings_surprise=0.08`、`scoring.indicators.fundamental.roe=0.07`、`scoring.indicators.fundamental.dividend=0.05`、`scoring.indicators.fundamental.analyst_revision=0.05`、`scoring.indicators.fundamental.margin_trend=0.1`、`scoring.indicators.fundamental.valuation_position=0.08`、`scoring.indicators.fundamental.peg=0.05`、`scoring.indicators.fundamental.order_backlog=0.07`、`scoring.indicators.fundamental.balance_sheet=0.05`、`scoring.indicators.technical.ma_alignment=0.3`、`scoring.indicators.technical.momentum=0.2`、`scoring.indicators.technical.breakout=0.15`、`scoring.indicators.technical.relative_strength=0.2`、`scoring.indicators.technical.volume_ratio=0.15`、`scoring.indicators.chips.foreign_net=0.17`、`scoring.indicators.chips.foreign_holding_change=0.08`、`scoring.indicators.chips.trust_holding=0.08`、`scoring.indicators.chips.major_holders=0.1`、`scoring.indicators.chips.pledge=0.05`、`scoring.indicators.chips.broker_branches=0.15`、`scoring.indicators.chips.trust_net=0.17`、`scoring.indicators.chips.margin=0.1`、`scoring.indicators.chips.securities_lending=0.1`

## 注意
- 免費模式只回測自選股：自選股是事後挑選的，結果有選擇偏差，不能代表整體模型績效
- 消息面無法可靠回測，回測未包含排雷濾網
- 處置／注意／全額交割沒有歷史資料，流動性只依日均量過濾
- 市值以目前股數 × 當日收盤估算

指紋：`51282bec851c4455`
