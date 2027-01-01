import { z } from "zod";

const count = z.number().int().nonnegative();
const fraction = z.number().nonnegative().lt(1);
const drawdown = z.number().nonpositive();
const interval = { start: z.iso.date(), end: z.iso.date() };
const performance = z.object({ cagr: z.number().nullable(), max_drawdown: drawdown, trades: count });
const rule = z.object({ trial: count, limit: z.number().positive().max(1), metrics: performance, stress: performance });
const validation = z.object({ total_return: z.number(), max_drawdown: drawdown });

const report = z.object({
  version: z.literal(1), ...interval,
  universe: count.positive(), days: count.positive(), trials: count.positive(), passed: count,
  max_holdings: count.positive(), min_trades: count, max_drawdown: drawdown,
  slippage: fraction, stress_slippage: fraction, fingerprint: z.string().regex(/^[a-f0-9]{16}$/),
  baseline: rule, candidate: rule.nullable(),
  folds: z.array(z.object({
    ...interval, winner: count.nullable(), baseline: validation, selected: validation,
  })),
  stability: z.array(z.object({
    trial: count, slippage: fraction, worst_drawdown: drawdown, lowest_return: z.number(),
    periods: count.positive(), breaches: count,
  })),
}).refine((r) => r.start <= r.end && r.passed <= r.trials && (r.passed > 0) === !!r.candidate &&
  r.baseline.trial === 0 && (r.candidate?.trial ?? 0) < r.trials &&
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
