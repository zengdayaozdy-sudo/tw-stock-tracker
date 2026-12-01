# 正式回測調參｜調參區間

期間 2023-01-02 至 2025-11-30｜回測股票 100 檔｜目標：最大回撤 ≥ -15%、交易至少 30 筆，年化報酬最高｜共試 75 組

| 組合 | 年化報酬 | 最大回撤 | 交易數 | 勝率 | 期望值 | 門檻 |
|---|---:|---:|---:|---:|---:|---|
| 基準（現行設定） | +42.5% | -26.3% | 357 | 40% | +2.9% | 不符合 |
| 最佳 | +43.5% | -14.7% | 216 | 48% | +4.5% | 符合 |
| 加權指數 | +25.7% | -28.7% | — | — | — | — |
| 0050（含息） | +36.2% | -27.5% | — | — | — | — |

## 最佳參數（相對現行設定的變動）

- `risk.stop_loss.percent`：0.1
- `risk.take_profit.trailing_percent`：0.08
- `risk.exit.min_score`：45
- `risk.position.max_holdings`：5
- `risk.trigger_window_days`：5
- `risk.institutional_buy_streak_days`：3
- `filters.market_light.bearish_threshold`：-3
- `risk.exit.breakeven_at`：0.08
- `risk.entry_conditions`：['above_ma60', 'volume_breakout_20d', 'institutional_buy_streak']
- `risk.exit.trailing_activation`：0.08

## 每個參數的測試結果

| 輪 | 參數 | 原值 → 選用 | 各值：年化／回撤／交易數 |
|---|---|---|---|
| 1 | `risk.stop_loss.percent` | 0.08 → 0.06 | 0.06：+46.9%／-22.4%／383；0.08：+42.5%／-26.3%／357；0.1：+48.7%／-26.6%／313；0.12：+47.5%／-28.9%／314 |
| 1 | `risk.stop_loss.bearish_market_percent` | 0.05 → 0.04 | 0.04：+52.0%／-20.5%／388；0.05：+46.9%／-22.4%／383；0.07：+51.8%／-21.6%／371 |
| 1 | `risk.take_profit.trailing_percent` | 0.1 → 0.08 | 0.08：+47.2%／-20.0%／430；0.1：+52.0%／-20.5%／388；0.15：+46.7%／-23.1%／356；0.2：+47.0%／-23.1%／353 |
| 1 | `risk.exit.trailing_activation` | 0.05 → 0.05 | 0.03：+49.1%／-22.4%／435；0.05：+47.2%／-20.0%／430；0.08：+48.9%／-21.4%／412 |
| 1 | `risk.exit.min_score` | 50 → 45 | 40：+50.0%／-19.5%／421；45：+46.1%／-19.4%／427；50：+47.2%／-20.0%／430；55：+51.0%／-21.9%／467 |
| 1 | `risk.exit.max_holding_days_no_gain` | 20 → 20 | 10：+43.6%／-21.4%／464；20：+46.1%／-19.4%／427；30：+46.0%／-22.6%／399；40：+46.7%／-21.7%／386 |
| 1 | `risk.position.risk_per_trade` | 0.015 → 0.01 | 0.01：+46.1%／-19.4%／427；0.015：+46.1%／-19.4%／427；0.02：+46.1%／-19.4%／427 |
| 1 | `risk.position.max_position_pct` | 0.12 → 0.1 | 0.1：+36.7%／-15.9%／427；0.12：+46.1%／-19.4%／427；0.15：+48.1%／-21.6%／413 |
| 1 | `risk.position.max_holdings` | 8 → 5 | 5：+17.2%／-12.6%／253；8：+36.7%／-15.9%／427；10：+43.7%／-22.9%／532 |
| 1 | `risk.trigger_window_days` | 3 → 1 | 1：+20.2%／-14.6%／268；3：+17.2%／-12.6%／253；5：+21.7%／-15.4%／272 |
| 1 | `risk.institutional_buy_streak_days` | 3 → 5 | 3：+20.2%／-14.6%／268；5：+21.9%／-12.9%／256 |
| 1 | `filters.market_light.bearish_threshold` | -2 → -3 | -1：+21.4%／-10.9%／233；-2：+21.9%／-12.9%／256；-3：+23.3%／-13.9%／270 |
| 1 | `risk.exit.breakeven_at` | None → 0.08 | None：+23.3%／-13.9%／270；0.05：+23.6%／-12.4%／283；0.08：+25.6%／-13.3%／284；0.12：+23.1%／-14.5%／271 |
| 1 | `risk.exit.bearish_exit_gain` | None → None | None：+25.6%／-13.3%／284；0.0：+22.3%／-18.2%／306；0.03：+22.7%／-16.7%／321 |
| 1 | `risk.entry_conditions` | ['above_ma60', 'ma_golden_cross', 'volume_breakout_20d', 'institutional_buy_streak'] → ['above_ma60', 'volume_breakout_20d', 'institutional_buy_streak'] | ['above_ma60', 'ma_golden_cross', 'volume_breakout_20d', 'institutional_buy_streak']：+25.6%／-13.3%／284；['above_ma60', 'volume_breakout_20d', 'institutional_buy_streak']：+25.9%／-9.7%／269；['volume_breakout_20d', 'institutional_buy_streak']：+18.9%／-10.1%／260 |
| 2 | `risk.stop_loss.percent` | 0.06 → 0.1 | 0.06：+25.9%／-9.7%／269；0.08：+25.6%／-11.6%／233；0.1：+26.0%／-7.1%／206；0.12：+19.0%／-8.7%／201 |
| 2 | `risk.stop_loss.bearish_market_percent` | 0.04 → 0.05 | 0.04：+26.0%／-7.1%／206；0.05：+26.8%／-8.1%／208；0.07：+25.9%／-9.8%／204 |
| 2 | `risk.take_profit.trailing_percent` | 0.08 → 0.08 | 0.08：+26.8%／-8.1%／208；0.1：+23.0%／-10.6%／193；0.15：+21.6%／-10.7%／197；0.2：+21.6%／-10.7%／197 |
| 2 | `risk.exit.trailing_activation` | 0.05 → 0.08 | 0.03：+26.8%／-8.5%／215；0.05：+26.8%／-8.1%／208；0.08：+27.9%／-10.4%／195 |
| 2 | `risk.exit.min_score` | 45 → 45 | 40：+22.6%／-10.3%／192；45：+27.9%／-10.4%／195；50：+24.5%／-10.3%／200；55：+24.5%／-11.1%／213 |
| 2 | `risk.exit.max_holding_days_no_gain` | 20 → 20 | 10：+11.3%／-16.8%／235；20：+27.9%／-10.4%／195；30：+25.9%／-7.7%／187；40：+20.4%／-10.2%／179 |
| 2 | `risk.position.risk_per_trade` | 0.01 → 0.015 | 0.01：+27.9%／-10.4%／195；0.015：+29.5%／-12.2%／195；0.02：+29.5%／-12.2%／195 |
| 2 | `risk.position.max_position_pct` | 0.1 → 0.12 | 0.1：+29.5%／-12.2%／195；0.12：+36.0%／-14.0%／195；0.15：+42.1%／-15.3%／195 |
| 2 | `risk.position.max_holdings` | 5 → 5 | 5：+36.0%／-14.0%／195；8：+52.7%／-19.2%／304；10：+46.8%／-21.3%／362 |
| 2 | `risk.trigger_window_days` | 1 → 5 | 1：+36.0%／-14.0%／195；3：+35.5%／-13.9%／198；5：+36.6%／-13.8%／199 |
| 2 | `risk.institutional_buy_streak_days` | 5 → 3 | 3：+43.5%／-14.7%／216；5：+36.6%／-13.8%／199 |
| 2 | `filters.market_light.bearish_threshold` | -3 → -3 | -1：+26.2%／-15.6%／209；-2：+33.7%／-18.0%／197；-3：+43.5%／-14.7%／216 |
| 2 | `risk.exit.breakeven_at` | 0.08 → 0.08 | None：+31.1%／-16.9%／211；0.05：+37.5%／-13.7%／237；0.08：+43.5%／-14.7%／216；0.12：+33.3%／-16.8%／214 |
| 2 | `risk.exit.bearish_exit_gain` | None → None | None：+43.5%／-14.7%／216；0.0：+35.2%／-16.0%／241；0.03：+33.5%／-15.9%／266 |
| 2 | `risk.entry_conditions` | ['above_ma60', 'volume_breakout_20d', 'institutional_buy_streak'] → ['above_ma60', 'volume_breakout_20d', 'institutional_buy_streak'] | ['above_ma60', 'ma_golden_cross', 'volume_breakout_20d', 'institutional_buy_streak']：+41.4%／-16.2%／228；['above_ma60', 'volume_breakout_20d', 'institutional_buy_streak']：+43.5%／-14.7%／216；['volume_breakout_20d', 'institutional_buy_streak']：+36.4%／-13.7%／219 |

## 評分權重比較（最佳風控參數下）

| 組合 | 年化報酬 | 最大回撤 | 交易數 | 勝率 | 期望值 | 門檻 |
|---|---:|---:|---:|---:|---:|---|
| 現行權重（因子研究後） | +43.5% | -14.7% | 216 | 48% | +4.5% | 符合 |
| 舊權重（2026-11 以前） | +19.5% | -15.8% | 213 | 41% | +2.7% | 不符合 |

注意：自選股是事後挑選的（選擇偏差），消息面不參與回測，結果偏樂觀；參數是在調參區間挑出來的，必須再用保留驗證區間驗證一次（backtest --holdout），驗證結果才代表實際可期待的水準。

最佳參數（可直接用於 backtest --set）：

```
--set risk.stop_loss.percent=0.1 --set risk.take_profit.trailing_percent=0.08 --set risk.exit.min_score=45 --set risk.position.max_holdings=5 --set risk.trigger_window_days=5 --set risk.institutional_buy_streak_days=3 --set filters.market_light.bearish_threshold=-3 --set risk.exit.breakeven_at=0.08 --set risk.entry_conditions=["above_ma60", "volume_breakout_20d", "institutional_buy_streak"] --set risk.exit.trailing_activation=0.08
```
