"""因子有效性研究：每個評分指標、面向分數、總分，對之後報酬到底有沒有預測力。

做法（橫斷面排序，與權重無關）：
- 每隔 step 個交易日取一天 D，用正式評分引擎（score_universe）算出當天每檔的指標分數、面向分數、總分
  （只用 D 以前已知的資料，與回測相同）
- 之後 h 個交易日的報酬減去同日全部股票平均＝超額報酬
- Rank IC：同一天「分數排名」與「超額報酬排名」的 Spearman 相關，取各日平均；
  t 值只用相隔至少 h 天的日期計算，避免報酬區間重疊高估顯著性
- 五分位價差：分數最高 20% 減最低 20% 的平均超額報酬
- 另外測幾個未納入評分的原始價格因子（短期反轉、中期動能），判斷是否該加入
調參區間與保留驗證區間分開列出：權重只依調參區間決定，保留區間只拿來對照。
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from typing import Any

import numpy as np
import pandas as pd

from engine.backtest.plan import CachedIndicators
from engine.backtest.runner import Context
from engine.config import Settings
from engine.scoring.model import DIMENSIONS, SPEC, score_universe

HORIZONS_DAYS = (5, 20, 60)


def _raw_factors(panel: pd.DataFrame, i: int) -> dict[str, pd.Series]:
    """未納入評分的原始價格因子，方向一律「數值越大越看好」。"""
    c = panel.iloc[: i + 1]
    last = c.iloc[-1]

    def ret(n: int, skip: int = 0) -> pd.Series:
        if len(c) <= n:
            return pd.Series(np.nan, index=panel.columns)
        return c.iloc[-1 - skip] / c.iloc[-1 - n] - 1

    ma20 = c.iloc[-20:].mean() if len(c) >= 20 else pd.Series(np.nan, index=panel.columns)
    return {
        "raw:reversal_5d": -ret(5),                       # 近 5 日跌越多越看好（短期反轉）
        "raw:reversal_20d": -ret(20),                     # 近 20 日跌越多越看好
        "raw:below_ma20": -(last / ma20 - 1),             # 低於月線越多越看好
        "raw:momentum_12_1": ret(240, 20),                # 一年動能（排除最近一個月）
        "raw:momentum_6_1": ret(120, 20),                 # 半年動能（排除最近一個月）
        "raw:low_vol_60d": -c.pct_change().iloc[-60:].std(),  # 低波動
    }


def _spearman(a: pd.Series, b: pd.Series) -> float | None:
    m = a.notna() & b.notna()
    if m.sum() < 10 or a[m].nunique() < 3:
        return None
    return float(a[m].rank().corr(b[m].rank()))


def _quintile_spread(score: pd.Series, ret: pd.Series) -> float | None:
    m = score.notna() & ret.notna()
    if m.sum() < 15:
        return None
    s, r = score[m], ret[m]
    q = pd.qcut(s.rank(method="first"), 5, labels=False)
    return float(r[q == 4].mean() - r[q == 0].mean())


def run_study(ctx: Context, settings: Settings, step: int = 5) -> dict[str, Any]:
    cfg = settings.scoring
    cached = CachedIndicators(ctx.frames, cfg)
    closes = pd.DataFrame({sid: f.prices["close"].astype(float) for sid, f in ctx.frames.items()}).sort_index()
    closes = closes[~closes.index.duplicated()]
    calendar = [ts for ts in ctx.calendar if ts in closes.index]
    pos = {ts: closes.index.get_loc(ts) for ts in calendar}

    rows: list[dict] = []  # 每天每個因子：{date, factor, h, ic, spread}
    panel: list[dict] = []  # 每天每檔：全部因子值與之後報酬（離線比較權重組合用）
    for n, ts in enumerate(calendar[::step]):
        d = ts.date()
        frames = {}
        for sid, f in ctx.frames.items():
            c = closes[sid].iloc[: pos[ts] + 1].dropna()
            cap = ctx.shares.get(sid) * float(c.iloc[-1]) if ctx.shares.get(sid) and not c.empty else None
            frames[sid] = replace(f, market_cap=cap)
        results = score_universe(settings, frames, ctx.groups, d, indicator_fn=cached)
        factors: dict[str, dict[str, float]] = {}
        for r in results:
            if r.status != "ok" or r.total is None:
                continue
            factors.setdefault(f"total:{r.horizon}", {})[r.stock_id] = r.total
            for dim in DIMENSIONS:
                factors.setdefault(f"dim:{dim}:{r.horizon}", {})[r.stock_id] = r.dimensions[dim]
            if r.horizon == "short":
                for item in r.breakdown["indicators"]:
                    if item.get("locked") or item.get("score") is None:
                        continue
                    # 缺值的中性分不算（只評估有資料時的預測力）
                    if item.get("note") and "資料缺漏" in item["note"]:
                        continue
                    factors.setdefault(f"ind:{item['key']}", {})[r.stock_id] = item["score"]
        scored_ids = list(factors.get("total:short", {}))
        for k, v in _raw_factors(closes[scored_ids], pos[ts]).items():
            factors[k] = v.dropna().to_dict()

        i = pos[ts]
        fwds = {h: (closes.iloc[i + h] / closes.iloc[i] - 1) for h in HORIZONS_DAYS if i + h < len(closes)}
        for sid in scored_ids:
            rec = {"date": d.isoformat(), "stock_id": sid}
            for name, vals in factors.items():
                rec[name] = vals.get(sid)
            for h, f in fwds.items():
                v = f.get(sid)
                rec[f"fwd_{h}"] = None if v is None or pd.isna(v) else float(v)
            panel.append(rec)
        for h in HORIZONS_DAYS:
            if i + h >= len(closes):
                continue
            fwd = closes.iloc[i + h] / closes.iloc[i] - 1
            fwd = fwd[scored_ids].dropna()
            excess = fwd - fwd.mean()
            for name, vals in factors.items():
                s = pd.Series(vals, dtype=float).reindex(excess.index)
                ic = _spearman(s, excess)
                if ic is None:
                    continue
                rows.append({"date": d, "factor": name, "h": h, "ic": ic,
                             "spread": _quintile_spread(s, excess), "n": int(s.notna().sum())})
        if n % 20 == 0:
            print(f"因子研究 {d}（{n + 1}/{len(calendar[::step])}）", flush=True)
    return {"rows": rows, "panel": panel, "step": step, "universe": len(ctx.frames)}


def summarize(rows: list[dict], start: date, end: date, step: int) -> pd.DataFrame:
    df = pd.DataFrame([r for r in rows if start <= r["date"] <= end])
    if df.empty:
        return df
    out = []
    for (factor, h), g in df.groupby(["factor", "h"]):
        g = g.sort_values("date")
        stride = max(1, int(np.ceil(h / step)))
        nonoverlap = g.iloc[::stride]["ic"]
        t = (nonoverlap.mean() / nonoverlap.std() * np.sqrt(len(nonoverlap))
             if len(nonoverlap) > 2 and nonoverlap.std() > 0 else np.nan)
        out.append({"factor": factor, "h": h, "ic": g["ic"].mean(), "t": t,
                    "hit": (g["ic"] > 0).mean(), "spread": g["spread"].mean(), "days": len(g),
                    "coverage": g["n"].mean()})
    return pd.DataFrame(out)


LABELS = {f"ind:{k}": v[3] for k, v in SPEC.items()}
_DIM = {"fundamental": "基本面", "technical": "技術面", "chips": "籌碼面"}
_HOR = {"short": "短線", "long": "中長線"}
LABELS.update({
    "total:short": "短線總分", "total:long": "中長線總分",
    **{f"dim:{d}:{h}": f"{_DIM[d]}（{_HOR[h]}）" for d in DIMENSIONS for h in _HOR},
    "raw:reversal_5d": "〔未納入〕近 5 日反轉", "raw:reversal_20d": "〔未納入〕近 20 日反轉",
    "raw:below_ma20": "〔未納入〕低於月線幅度", "raw:momentum_12_1": "〔未納入〕一年動能（排除近月）",
    "raw:momentum_6_1": "〔未納入〕半年動能（排除近月）", "raw:low_vol_60d": "〔未納入〕低波動",
})


def render(result: dict, periods: dict[str, tuple[date, date]]) -> str:
    lines = ["# 因子有效性研究", "",
             f"{result['universe']} 檔｜每 {result['step']} 個交易日取樣｜超額報酬＝個股報酬 − 同日全部股票平均", "",
             "IC：分數排名與之後超額報酬排名的相關，正值代表分數越高之後越強；|t| ≥ 2 才算顯著。",
             "價差：分數最高 20% 減最低 20% 的平均超額報酬。", ""]
    for name, (s, e) in periods.items():
        df = summarize(result["rows"], s, e, result["step"])
        lines += [f"## {name}（{s} 至 {e}）", ""]
        if df.empty:
            lines += ["無資料", ""]
            continue
        piv = {h: df[df.h == h].set_index("factor") for h in HORIZONS_DAYS}
        lines += ["| 因子 | " + " | ".join(f"{h} 日 IC | t | 價差" for h in HORIZONS_DAYS) + " | 涵蓋檔數 |",
                  "|---|" + "---|---|---|" * len(HORIZONS_DAYS) + "---|"]
        order = sorted(df.factor.unique(), key=lambda f: (f.split(":")[0] != "total", f.split(":")[0] != "dim",
                                                          f.split(":")[0] == "raw", f))
        for f in order:
            cells = []
            for h in HORIZONS_DAYS:
                if f in piv[h].index:
                    r = piv[h].loc[f]
                    cells.append(f"{r.ic:+.3f} | {r.t:+.1f} | {r.spread:+.2%}")
                else:
                    cells.append("— | — | —")
            cov = piv[20].loc[f].coverage if f in piv[20].index else float("nan")
            lines.append(f"| {LABELS.get(f, f)} | " + " | ".join(cells) + f" | {cov:.0f} |")
        lines.append("")
    lines += ["注意：只涵蓋自選股（事後挑選，有選擇偏差）；指標缺值的股票不列入該指標的計算。"]
    return "\n".join(lines) + "\n"
