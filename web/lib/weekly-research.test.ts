import { describe, expect, it } from "vitest";
import { exceededLimit, weeklyReport, weeklyRules } from "./weekly-research";

const stats = { cagr: 0.24, max_drawdown: -0.12, trades: 70 };
const rule = { trial: 0, limit: 0.12, metrics: stats, stress: stats };
const validation = { total_return: 0, max_drawdown: 0 };
const fold = { start: "2025-01-01", end: "2025-12-31", winner: 0, baseline: validation, selected: validation };
const annual = { trial: 1, slippage: 0.005, worst_drawdown: -0.16, lowest_return: 0, periods: 9, breaches: 1 };
const input = {
  version: 1, start: "2023-01-03", end: "2025-12-31", universe: 100, days: 724, trials: 216, passed: 36,
  max_holdings: 10, min_trades: 30, max_drawdown: -0.15, slippage: 0.001, stress_slippage: 0.003,
  fingerprint: "123456789abcdef0", baseline: rule, candidate: { ...rule, trial: 1 },
  folds: [fold], stability: [annual],
};

describe("每週回測摘要", () => {
  it("相容舊摘要，固定對照組必須沿用原始基準且不能把缺少的一年期當作零回撤", () => {
    expect(weeklyReport(input)?.reference).toBeUndefined();
    const row = { ...stats, baseline: true, limit: 0.12, periods: 36, breaches: 0, rolling_worst: -0.08,
      worst_drawdown: -0.14, delayed_drawdown: -0.16, delayed_trades: 62 };
    const second = { ...row, baseline: false, limit: 0.05 };
    const reference = { delay_days: 14, entry_score: 70, exit_score: 50, trailing_percent: 0.08, breakeven_at: null,
      slips: [0.001, 0.002, 0.003, 0.005], rows: [row, second] };
    expect(weeklyReport({ ...input, reference })?.reference?.rows).toEqual([row, second]);
    const odd = { missing: 0, no_volume: 3, insufficient: 1, bought: 12, sold: 11, metrics: stats };
    const odd_lots = { expected: 72100, available: 72098, zero_volume: 40, fingerprint: "1".repeat(16),
      rows: reference.rows.map(({ limit }) => ({ limit, standard: odd, delayed: { ...odd, missing: 1, metrics: null } })) };
    const withQuotes = (patch = {}) =>
      weeklyReport({ ...input, reference: { ...reference, odd_lots: { ...odd_lots, ...patch } } });
    expect(withQuotes()?.reference?.odd_lots).toEqual(odd_lots);
    expect(withQuotes({ available: 0, zero_volume: 0, rows: [] })).not.toBeNull();
    expect(withQuotes({ available: 80_000 })).toBeNull();
    expect(withQuotes({ rows: odd_lots.rows.slice(1) })).toBeNull();
    expect(withQuotes({ rows: odd_lots.rows.map((r) => ({ ...r, standard: { ...odd, missing: 1 } })) })).toBeNull();
    expect(weeklyReport({ ...input, reference: { ...reference, rows: reference.rows.map((r) => (
      { ...r, periods: 0, rolling_worst: null }
    )) } })?.reference?.rows[1].rolling_worst).toBeNull();
    for (const rows of [[row], [second, row], [{ ...row, cagr: 0.15 }, second],
      [row, { ...second, breaches: 37 }], [row, { ...second, periods: 0 }]]) {
      expect(weeklyReport({ ...input, reference: { ...reference, rows } })).toBeNull();
    }
  });
  it("保留零值與缺值，另外判斷一年期的回撤是否超標", () => {
    const report = weeklyReport(input)!;
    expect(report.folds[0].winner).toBe(0);
    expect(report.folds[0].selected.total_return).toBe(0);
    expect(weeklyRules(report).length).toBe(2);
    expect(exceededLimit(report, 1)).toBe(true);
    expect(exceededLimit(report, 0)).toBe(false);
    const noTrades = { ...rule, metrics: { ...stats, trades: 0, cagr: null } };
    expect(weeklyReport({ ...input, baseline: noTrades })?.baseline.metrics.cagr).toBeNull();
  });
  it("現行入選與沒有合格組都只列一組，無合格不冒充現行入選", () => {
    expect(weeklyRules(weeklyReport({ ...input, candidate: rule, stability: [] })!)).toEqual([rule]);
    const none = weeklyReport({ ...input, candidate: null, passed: 0, stability: [] })!;
    expect(none.candidate).toBeNull();
    expect(weeklyRules(none)).toEqual([rule]);
  });
  it("資料不完整或版本不符時不顯示數字", () => {
    for (const bad of [null, {}, { version: 2 }, { ...input, candidate: null }, { ...input, passed: 218 },
      { ...input, stability: [{ ...annual, breaches: 10 }] }, { ...input, start: "2027-01-01" },
      { ...input, folds: [{ ...fold, end: "2026-01-01" }] }, { ...input, version: 2 }]) {
      expect(weeklyReport(bad)).toBeNull();
    }
  });
});
