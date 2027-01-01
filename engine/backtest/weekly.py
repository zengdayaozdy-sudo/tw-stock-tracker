"""只在調參區間做網格搜尋與向前驗證。保留區間不參與每週排程。"""

from __future__ import annotations

import json
from dataclasses import replace
from itertools import product
from pathlib import Path
from statistics import median

from engine.adjust import adjust_points
from engine.backtest.plan import Planner
from engine.backtest.report import build_metrics, cagr, max_drawdown
from engine.backtest.runner import BacktestError, _groups_of, apply_overrides, fingerprint, load_context, periods
from engine.backtest.sim import simulate
from engine.backtest.tune import Trial, _as_overrides, current_value, load_tune_config
from engine.config import load_settings

MIN_SCORE = "scoring.selection.min_total"
POSITION_LIMIT = "risk.position.max_position_pct"
REPLAY_KEYS = {MIN_SCORE, "risk.exit.min_score", POSITION_LIMIT,
               "risk.take_profit.trailing_percent", "risk.exit.breakeven_at", "risk.position.risk_per_trade",
               "risk.position.max_holdings", "risk.exit.trailing_activation", "risk.exit.bearish_exit_gain",
               "risk.exit.max_holding_days_no_gain"}


def variants(settings, grid):
    if set(grid) - REPLAY_KEYS:
        raise BacktestError("這些參數需要重新產生訊號，不能共用計畫")
    floor = current_value(settings, MIN_SCORE)
    if any(x < floor for x in grid.get(MIN_SCORE, [])):
        raise BacktestError("不能從既有訊號還原較低的入選門檻")
    yield {}
    seen = set()
    for values in product(*grid.values()):
        changes = {k: v for k, v in zip(grid, values, strict=True) if v != current_value(settings, k)}
        key = json.dumps(changes, sort_keys=True)
        if changes and key not in seen:
            seen.add(key)
            yield changes


def screen(plans, minimum):
    # 入選門檻只在排名之後套用。調高門檻時同步移除未達標的週期。
    result = {}
    for d, plan in plans.items():
        kept = []
        for c in plan.candidates:
            if c.score >= minimum:
                horizons = [h for h in c.horizons if plan.scores[c.stock_id][h]["total"] >= minimum]
                kept.append(replace(c, horizons=horizons))
        result[d] = replace(plan, candidates=kept)
    return result


def replay(ctx, plans, settings, changes, calendar=None, stress=None):
    if calendar is None:
        calendar = ctx.calendar
    values = dict(changes)
    if stress is not None:
        values["backtest.slippage"] = stress
    s = apply_overrides(settings, _as_overrides(values))
    if MIN_SCORE in changes:
        plans = screen(plans, changes[MIN_SCORE])
    r = simulate(plans, {sid: f.prices for sid, f in ctx.frames.items()}, calendar, s, _groups_of(ctx.groups))
    if r["anomalies"] or len(r["equity"]) != len(calendar):
        raise BacktestError("交易模擬出現異常或淨值不完整")
    benchmarks = {k: ctx.series[k] for k in s.backtest["benchmarks"] if ctx.series.get(k)}
    if "etf_0050" in benchmarks:
        benchmarks["etf_0050"] = adjust_points(benchmarks["etf_0050"], ctx.adj_0050)
    metrics = build_metrics(r, benchmarks, calendar[0].date(), calendar[-1].date())
    return metrics, r


def prefix(result, cutoff):
    points = [(d, v) for d, v in result["equity"] if d < cutoff]
    return {"cagr": cagr(points), "max_drawdown": max_drawdown(points),
            "trades": sum(t["closed"] < cutoff.isoformat() for t in result["trades"])}


def windows(calendar, folds):
    n = len(calendar)
    if folds < 1 or n // (2 * folds) < 2:
        raise BacktestError("向前驗證區間不足")
    edges = [n * (folds + i) // (2 * folds) for i in range(folds + 1)]
    return [calendar[a:b] for a, b in zip(edges[:-1], edges[1:], strict=True)]


def trial(ctx, plans, settings, changes, splits):
    metrics, result = replay(ctx, plans, settings, changes)
    return {"changes": changes, "metrics": metrics, "prefix": [prefix(result, w[0].date()) for w in splits]}


def choose(rows, obj, fold=None):
    valid = []
    for i, row in enumerate(rows):
        m = row["metrics"] if fold is None else row["prefix"][fold]
        t = Trial(row["changes"], m, 0)
        if t.feasible(obj) and m["cagr"] is not None:
            valid.append((t.key(obj), -i))
    return -max(valid)[1] if valid else None


def stress_results(rows, objective):
    passed = [i for i, row in enumerate(rows)
              if Trial({}, row["metrics"], 0).feasible(objective)
              and Trial({}, row["stress"], 0).feasible(objective)]
    return {"passed": len(passed),
            "best_stress": max(passed, key=lambda i: Trial({}, rows[i]["metrics"], 0).key(objective), default=None)}


def quarterly_windows(calendar, stop):
    """每季起算四季，排除尚未結束的季別和整月缺資料的區間。"""
    quarters = calendar.to_period("Q")
    for q in quarters.unique():
        if (q + 3).end_time.date() > stop:
            break
        dates = calendar[(quarters >= q) & (quarters <= q + 3)]
        if len(dates.to_period("M").unique()) == 12:
            yield dates


def stability(ctx, plans, settings, summary, extra_slippage):
    """固定已選組合，逐季從現金重播。僅檢查風險，不以重疊樣本重新排名。"""
    periods = list(quarterly_windows(ctx.calendar, ctx.stop))
    if not periods:
        return []
    slips = sorted({summary["slippage"], summary["stress_slippage"], *extra_slippage})
    if any(not 0 <= v < 1 for v in slips):
        raise BacktestError("滑價比例必須介於 0（含）到 1（不含）")
    trials = summary["trials"]
    checks = {0: "現行"}
    selected = summary["best_stress"]
    if selected is not None and selected != 0:
        checks[selected] = "雙重合格組"
    limits = [(t["changes"][POSITION_LIMIT], i) for i, t in enumerate(trials)
              if set(t["changes"]) == {POSITION_LIMIT} and t["changes"][POSITION_LIMIT] < summary["position_limit"]]
    if limits:
        limit, i = min(limits)
        checks.setdefault(i, f"僅限單檔 {limit:.0%}")
    result = []
    for index, name in checks.items():
        for slip in slips:
            tests = []
            for dates in periods:
                m, _ = replay(ctx, plans, settings, trials[index]["changes"], dates, stress=slip)
                tests.append({k: m[k] for k in ("start", "end", "total_return", "max_drawdown", "trades")})
            returns = [t["total_return"] for t in tests]
            drawdowns = [t["max_drawdown"] for t in tests]
            result.append({"trial": index, "name": name, "slippage": slip, "windows": tests,
                           "median_return": median(returns), "lowest_return": min(returns),
                           "worst_drawdown": min(drawdowns),
                           "breaches": sum(d < summary["objective"]["max_drawdown"] for d in drawdowns)})
    return result


def evaluate_search(ctx, plans, settings, cfg, rows):
    objective = cfg["objective"]
    weekly = cfg["weekly"]
    best = choose(rows, objective)
    summary = {"universe": len(ctx.frames), "days": len(ctx.calendar), "warnings": ctx.warnings,
               "objective": objective, "best": best, "folds": [], "trials": rows,
               "feasible": sum(Trial({}, row["metrics"], 0).feasible(objective) for row in rows),
               "stress_slippage": weekly["stress_slippage"], "slippage": settings.backtest["slippage"],
               "max_holdings": settings.risk["position"]["max_holdings"],
               "position_limit": current_value(settings, POSITION_LIMIT),
               "capital": settings.backtest["initial_capital"]}
    for i, w in enumerate(windows(ctx.calendar, weekly["folds"])):
        winner = choose(rows, objective, i)
        base, _ = replay(ctx, plans, settings, {}, w)
        selected = base
        if winner:
            selected, _ = replay(ctx, plans, settings, rows[winner]["changes"], w)
        summary["folds"].append({"winner": winner, "baseline": base, "selected": selected})
    for i, row in enumerate(rows):
        # 純部位對照也測試高滑價，便於單獨檢視上限對回撤的影響。
        if i == 0 or set(row["changes"]) == {POSITION_LIMIT} or Trial({}, row["metrics"], 0).feasible(objective):
            row["stress"], _ = replay(ctx, plans, settings, row["changes"], stress=weekly["stress_slippage"])
    summary.update(stress_results(rows, objective))
    return summary


def render(summary):
    def pct(x):
        return f"{x:+.2%}" if x is not None else "—"

    def row(label, m):
        win = f"{m['win_rate']:.2%}" if m["win_rate"] is not None else "—"
        return (f"| {label} | {m['start']} ～ {m['end']} | {pct(m['total_return'])} | {pct(m['cagr'])} | "
                f"{pct(m['max_drawdown'])} | {m['trades']} | {win} |")

    trials = summary["trials"]
    best = summary["best"]
    base = trials[0]["metrics"]
    obj = summary["objective"]

    def changes(index):
        if index is None:
            return "無合格組合，沿用現行設定"
        edits = trials[index]["changes"]
        return "、".join(f"`{k}={json.dumps(v)}`" for k, v in edits.items()) or "現行設定"

    header = ["| 組合 | 期間 | 區間報酬 | 年化 | 最大回撤 | 平倉筆數 | 勝率 |", "|---|---|---:|---:|---:|---:|---:|"]
    lines = [
        "# 台股自選股回測與向前驗證", "",
        f"{summary['universe']} 檔，調參區間 {summary['days']} 個交易日。起始資金 {summary['capital']:,} 元，"
        f"計入手續費、證交稅及每次成交 {summary['slippage']:.2%} 滑價設定。",
        "", f"共比較 {len(trials)} 組，{summary['feasible']} 組符合最大回撤不超過 {abs(obj['max_drawdown']):.0%}、"
        f"至少平倉 {obj['min_trades']} 筆。依年化排序，結果僅供研究，未變更正式參數。",
        "", f"調參結果為 {changes(best)}。", "", *header, row("現行", base)]
    if best is not None:
        lines.append(row("調參入選", trials[best]["metrics"]))
    for key, label in [("taiex", "加權指數"), ("etf_0050", "0050 還原")]:
        if key in base["benchmarks"]:
            lines.append(row(label, {**base, **base["benchmarks"][key], "trades": "—", "win_rate": None}))
    robust = summary["best_stress"]
    lines += ["", f"## 滑價壓力測試（每次 {summary['stress_slippage']:.2%}）", "",
              f"兩種滑價下都合格的有 {summary['passed']} 組。按原滑價年化排序，首選為 {changes(robust)}。", "",
              *header, row("現行", trials[0]["stress"])]
    if best is not None:
        lines.append(row("調參入選", trials[best]["stress"]))
    if robust is not None:
        lines += [row("雙重合格組（原滑價）", trials[robust]["metrics"]),
                  row("雙重合格組（高滑價）", trials[robust]["stress"])]
    if "position_limit" in summary:
        limits = [(r["changes"].get(POSITION_LIMIT, summary["position_limit"]), r) for r in trials
                  if not set(r["changes"]) - {POSITION_LIMIT}]
        lines += ["", "## 單檔部位上限對照", "",
                  f"持股上限為 {summary['max_holdings']} 檔，僅改單檔比例。現行為 {summary['position_limit']:.0%}。",
                  "", "| 單檔上限 | 年化 | 最大回撤 | 高滑價年化 | 高滑價最大回撤 | 平倉筆數 |",
                  "|---:|---:|---:|---:|---:|---:|"]
        for limit, trial_row in sorted(limits, key=lambda pair: pair[0]):
            m, stress = trial_row["metrics"], trial_row["stress"]
            lines.append(f"| {limit:.0%} | {pct(m['cagr'])} | {pct(m['max_drawdown'])} | "
                         f"{pct(stress['cagr'])} | {pct(stress['max_drawdown'])} | {m['trades']} |")
    lines += ["", "## 向前驗證", "", "只用每段開始前的淨值及已平倉交易選參數，下一段雙方都從現金開始。"
              "各段重新選參數，檢驗選擇方法。短期以區間報酬為主。", "", *header]
    for n, fold in enumerate(summary["folds"], 1):
        lines += [row(f"第 {n} 段現行", fold["baseline"]),
                  row(f"第 {n} 段 {changes(fold['winner'])}", fold["selected"])]
    if summary.get("stability"):
        lines += ["", "## 分季起算的一年期壓力測試", "",
                  f"每季以現金起算四季。超標指該段最大回撤超過 {abs(obj['max_drawdown']):.0%}。"
                  "各期互相重疊，僅用於檢查選參後的風險，不重新排名。", "",
                  "| 組合 | 滑價 | 報酬中位數 | 最低報酬 | 最深回撤 | 超標期數 |",
                  "|---|---:|---:|---:|---:|---:|"]
        for r in summary["stability"]:
            lines.append(f"| {r['name']} | {r['slippage']:.2%} | {pct(r['median_return'])} | "
                         f"{pct(r['lowest_return'])} | {pct(r['worst_drawdown'])} | {r['breaches']}/{len(r['windows'])} |")
    if "review" in summary:
        lines += ["", "## 近一年歷史重播", "", "此期間與先前研究重疊，屬歷史對照，未用來計算排名。"
                  "各組均從現金開始。", "", *header]
        for label, m in summary["review"].items():
            lines.append(row(label, m))
        review = summary["review"]["現行"]
        for key, label in [("taiex", "加權指數"), ("etf_0050", "0050 還原")]:
            if key in review["benchmarks"]:
                lines.append(row(label, {**review, **review["benchmarks"][key], "trades": "—", "win_rate": None}))
    lines += ["", "## 判讀限制", "", *[f"- {w}" for w in summary["warnings"]],
              "- 以調參期末還原價計算，歷史跳動單位、整張股數和當時實際成交可能有差異。",
              "- 未計入 Finnhub 國際事件。滑價依模擬器成交範圍及限價規則套用。",
              "- 收盤形成訊號，次一交易日限價買進。買進當日收盤後才掛停損，未模擬同日盤中停損。",
              "- 分段驗證仍受既有選股及歷史研究影響。回測獲利及回撤均不保證延續。", ""]
    if "fingerprint" in summary:
        lines += [f"回測輸入指紋 `{summary['fingerprint']}`", ""]
    return "\n".join(lines)


def save(summary, out):
    out.mkdir(parents=True, exist_ok=True)
    (out / "weekly.json").write_text(json.dumps(summary, ensure_ascii=False, allow_nan=False), encoding="utf-8")
    (out / "weekly.md").write_text(render(summary), encoding="utf-8")


def main():
    from engine.db import connect
    from engine.repository import Repository

    settings, cfg = load_settings(), load_tune_config()
    with connect() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        repo = Repository(conn)
        end = repo.latest_series_date("taiex")
        if not end:
            raise BacktestError("缺少加權指數資料")
        ctx = load_context(settings, repo, *periods(settings, end)["tune"])
    planner = Planner(settings, ctx.frames, ctx.groups, ctx.series, ctx.shares)
    plans = {}
    for i, d in enumerate(ctx.calendar.date):
        plans[d] = planner.day(d)
        if i % 100 == 0:
            print(f"產生每日計畫 {i + 1}/{len(ctx.calendar)}", flush=True)
    splits = windows(ctx.calendar, cfg["weekly"]["folds"])
    rows = []
    for changes in variants(settings, cfg["weekly"]["grid"]):
        rows.append(trial(ctx, plans, settings, changes, splits))
        if len(rows) % 10 == 0:
            print(f"已完成 {len(rows)} 組", flush=True)
    summary = evaluate_search(ctx, plans, settings, cfg, rows)
    summary["stability"] = stability(ctx, plans, settings, summary, cfg["weekly"].get("rolling_extra_slippage", []))
    summary["fingerprint"] = fingerprint(settings, ctx)
    save(summary, Path("reports"))


if __name__ == "__main__":
    main()
