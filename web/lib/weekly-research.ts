import { z } from "zod";

const count = z.number().int().nonnegative();
const fraction = z.number().nonnegative().lt(1);
const drawdown = z.number().nonpositive();
const interval = { start: z.iso.date(), end: z.iso.date() };
const performance = z.object({ cagr: z.number().nullable(), max_drawdown: drawdown, trades: count });
const rule = z.object({ trial: count, limit: z.number().positive().max(1), metrics: performance, stress: performance });
const validation = z.object({ total_return: z.number(), max_drawdown: drawdown });
const oddRun = z.object({
  missing: count, no_volume: count, insufficient: count, bought: count, sold: count,
  metrics: performance.nullable(),
}).refine((v) => (v.missing > 0) === (v.metrics === null) && v.sold <= v.bought &&
  (!v.metrics || v.sold <= v.metrics.trades));
const oddLots = z.object({
  expected: count, available: count, zero_volume: count, fingerprint: z.string().regex(/^[a-f0-9]{16}$/),
  rows: z.array(z.object({ limit: z.number().positive().max(1), standard: oddRun, delayed: oddRun })),
}).refine((v) => v.available <= v.expected && v.zero_volume <= v.available &&
  (v.available > 0) === (v.rows.length > 0));
const reference = z.object({
  delay_days: count.positive(), entry_score: z.number().min(0).max(100), exit_score: z.number().min(0).max(100),
  trailing_percent: fraction, breakeven_at: fraction.nullable(),
  slips: z.array(fraction).min(1),
  odd_lots: oddLots.optional(),
  rows: z.array(performance.extend({
    baseline: z.boolean(), limit: z.number().positive().max(1),
    worst_drawdown: drawdown, delayed_drawdown: drawdown, delayed_trades: count,
    rolling_worst: drawdown.nullable(), breaches: count, periods: count,
  })).min(2),
}).refine((r) => r.slips.every((v, i) => i === 0 || r.slips[i - 1] < v) &&
  (!r.odd_lots?.available || (r.odd_lots.rows.length === r.rows.length &&
    r.odd_lots.rows.every((v, i) => v.limit === r.rows[i].limit))) &&
  r.rows.every((row, i) => row.baseline === (i === 0) && row.breaches <= row.periods &&
    row.worst_drawdown <= row.max_drawdown && row.periods === r.rows[0].periods &&
    row.periods % r.slips.length === 0 && (row.rolling_worst === null) === (row.periods === 0)));

const report = z.object({
  version: z.literal(1), ...interval,
  universe: count.positive(), days: count.positive(), trials: count.positive(), passed: count,
  max_holdings: count.positive(), min_trades: count, max_drawdown: drawdown,
  slippage: fraction, stress_slippage: fraction, fingerprint: z.string().regex(/^[a-f0-9]{16}$/),
  baseline: rule, candidate: rule.nullable(),
  reference: reference.optional(),
  folds: z.array(z.object({
    ...interval, winner: count.nullable(), baseline: validation, selected: validation,
  })),
  stability: z.array(z.object({
    trial: count, slippage: fraction, worst_drawdown: drawdown, lowest_return: z.number(),
    periods: count.positive(), breaches: count,
  })),
}).refine((r) => r.start <= r.end && r.passed <= r.trials && (r.passed > 0) === !!r.candidate &&
  r.baseline.trial === 0 && (r.candidate?.trial ?? 0) < r.trials &&
  (!r.reference || (r.reference.slips.includes(r.slippage) && r.reference.slips.includes(r.stress_slippage) &&
    r.reference.rows[0].limit === r.baseline.limit &&
    r.reference.rows[0].max_drawdown === r.baseline.metrics.max_drawdown &&
    r.reference.rows[0].cagr === r.baseline.metrics.cagr && r.reference.rows[0].trades === r.baseline.metrics.trades)) &&
  r.folds.every((f) => f.start >= r.start && f.start <= f.end && f.end <= r.end && (f.winner ?? 0) < r.trials) &&
  r.stability.every((s) => s.breaches <= s.periods && (s.trial === 0 || s.trial === r.candidate?.trial)));

export function weeklyReport(detail: unknown) {
  const check = report.safeParse(detail);
  return check.success ? check.data : null;
}

export type WeeklyReport = z.infer<typeof report>;

export function weeklyRules(r: WeeklyReport) {
  return r.candidate && r.candidate.trial !== 0 ? [r.baseline, r.candidate] : [r.baseline];
}

export function exceededLimit(r: WeeklyReport, trial: number) {
  return r.stability.some((row) => row.trial === trial && row.breaches > 0);
}
