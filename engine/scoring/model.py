"""評分模型：指標百分位 → 面向分數 → 短線／中長線總分，並產生評分拆解。

免費模式：指標分數 = 「與自身近 3 年歷史比較」與「與自選股同族群比較」的百分位平均。
付費模式（market_percentile）：指標分數 = 全市場同產業、同市值組的百分位。
"""

from __future__ import annotations

import math
from bisect import bisect_left, bisect_right
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from functools import lru_cache
from typing import Any

import numpy as np
import pandas as pd

from engine.config import Settings
from engine.scoring.indicators import DAILY, Indicator, StockFrames, compute_all

HORIZONS = ("short", "long")
DIMENSIONS = ("fundamental", "technical", "chips")
DIMENSION_LABELS = {"fundamental": "基本面", "technical": "技術面", "chips": "籌碼面"}

# 指標：(面向, 方向 +1 越高越好／-1 越低越好, 計分方式, 中文名稱)
SPEC: dict[str, tuple[str, int, str, str]] = {
    "revenue_growth": ("fundamental", 1, "revenue", "月營收成長"),
    "revenue_acceleration": ("fundamental", 1, "percentile", "營收成長加速"),
    "earnings_surprise": ("fundamental", 1, "percentile", "財報優於過去趨勢"),
    "peg": ("fundamental", -1, "percentile", "本益成長比"),
    "order_backlog": ("fundamental", 1, "percentile", "存貨天數與合約負債"),
    "analyst_revision": ("fundamental", 1, "percentile", "分析師 EPS 預估上修"),
    "eps_growth": ("fundamental", 1, "percentile", "EPS 年增率"),
    "margin_trend": ("fundamental", 1, "percentile", "毛利率與營益率改善"),
    "roe": ("fundamental", 1, "percentile", "ROE"),
    "valuation_position": ("fundamental", -1, "percentile", "估值位置"),
    "balance_sheet": ("fundamental", -1, "percentile", "負債比"),
    "dividend": ("fundamental", 1, "percentile", "殖利率"),
    "ma_alignment": ("technical", 1, "absolute", "均線多頭排列"),
    "momentum": ("technical", 1, "percentile", "動能"),
    "volume_ratio": ("technical", 1, "percentile", "量能"),
    "breakout": ("technical", 1, "percentile", "突破 20 日區間"),
    "relative_strength": ("technical", 1, "percentile", "半年相對大盤強弱"),
    "foreign_net": ("chips", 1, "percentile", "外資買超"),
    "trust_net": ("chips", 1, "percentile", "投信買超"),
    "foreign_holding_change": ("chips", 1, "percentile", "外資持股增加"),
    "margin": ("chips", -1, "percentile", "融資減少"),
    "major_holders": ("chips", 1, "percentile", "大戶持股增加"),
    "broker_branches": ("chips", 1, "percentile", "主力分點集中"),
    "trust_holding": ("chips", 1, "percentile", "投信持股佔股本"),
    "securities_lending": ("chips", -1, "percentile", "借券賣出減少"),
    "pledge": ("chips", 1, "absolute", "董監質押比"),
}

# 需要功能開關的指標：未解鎖時權重平均分給同面向其他指標，評分拆解以鎖頭列出
INDICATOR_FEATURES = {"broker_branches": "broker_branches", "analyst_revision": "analyst_estimates"}


def locked_indicators(settings: Settings, dimension: str) -> list[str]:
    keys = settings.scoring["indicators"][dimension]
    return [k for k in keys if k in INDICATOR_FEATURES and not settings.enabled(INDICATOR_FEATURES[k])]


@dataclass
class ScoreResult:
    stock_id: str
    date: date
    horizon: str
    status: str = "ok"
    total: float | None = None
    dimensions: dict[str, float] = field(default_factory=dict)
    breakdown: dict[str, Any] = field(default_factory=dict)

    def row(self) -> dict:
        return {
            "stock_id": self.stock_id,
            "date": self.date,
            "horizon": self.horizon,
            "total": self.total,
            "fundamental": self.dimensions.get("fundamental"),
            "technical": self.dimensions.get("technical"),
            "chips": self.dimensions.get("chips"),
            "breakdown": self.breakdown,
            "status": self.status,
        }


# ---------- 權重 ----------

def indicator_weights(settings: Settings, horizon: str, dimension: str, small_cap: bool = False) -> dict[str, float]:
    cfg = settings.scoring
    w = dict(cfg["indicators"][dimension])
    if horizon == "short":
        for k in cfg.get("long_only_indicators", []):
            w.pop(k, None)
    for key, target in (cfg.get("horizon_overrides", {}).get(horizon, {}).get(dimension) or {}).items():
        if key in w:
            others = sum(v for k, v in w.items() if k != key)
            scale = (1 - target) / others if others else 0
            w = {k: (target if k == key else v * scale) for k, v in w.items()}
    for key in locked_indicators(settings, dimension):
        if key in w:
            freed = w.pop(key)  # 未解鎖時依比例分給同面向其他「有權重」的指標（權重 0 的指標維持不計分）
            rest = sum(w.values())
            w = {k: v + freed * v / rest for k, v in w.items()} if rest else w
    if dimension == "chips" and small_cap:
        for key in ("trust_net", "trust_holding"):  # 投信在中小型股權重加成（第 6.5 節）
            if key in w:
                w[key] *= cfg["small_cap"]["trust_weight_boost"]
    total = sum(w.values())
    return {k: v / total for k, v in w.items()}


def horizon_skips(cfg: dict, horizon: str, key: str) -> bool:
    return horizon == "short" and key in cfg.get("long_only_indicators", [])


# ---------- 百分位 ----------

def percentile(values: np.ndarray | list[float], x: float) -> float | None:
    v = np.asarray(values, dtype=float)
    v = v[~np.isnan(v)]
    if v.size == 0 or x is None or math.isnan(x):
        return None
    return float(((v < x).sum() + 0.5 * (v == x).sum()) / v.size * 100)


@lru_cache(maxsize=128)
def _start(as_of: date, years: int) -> pd.Timestamp:
    return pd.Timestamp(as_of) - pd.DateOffset(years=years)


def self_percentile(ind: Indicator, as_of: date, cfg: dict) -> float | None:
    hist = ind.history_values(as_of, after=_start(as_of, cfg["lookback_years"]))
    if not len(hist) or len(hist) < cfg["min_observations"][ind.freq]:
        return None
    # Indicator 已剔除缺值。並列者按平均名次計算，與 percentile 相同。
    x = hist[-1]
    # 保持 Python float，避免 NumPy scalar 在後續 round 時改變臨界分數。
    return float((np.count_nonzero(hist < x) + 0.5 * np.count_nonzero(hist == x)) / len(hist) * 100)


# ---------- 比較對象 ----------

def peer_sets(
    settings: Settings, stocks: dict[str, StockFrames], groups: dict[str, tuple[str, set[str]]]
) -> dict[str, frozenset[str]]:
    """每檔股票的比較對象（含自己）。"""
    ids = set(stocks)
    cfg = settings.scoring
    out: dict[str, frozenset[str]] = {}
    if settings.enabled("market_percentile"):
        caps = sorted(((s.market_cap or 0, sid) for sid, s in stocks.items()), reverse=True)
        large = {sid for _, sid in caps[: cfg["large_cap_top_n"]] if stocks[sid].market_cap}
        by_bucket_industry: dict[tuple[bool, str | None], set[str]] = {}
        by_bucket: dict[bool, set[str]] = {}
        for sid, s in stocks.items():
            b = sid in large
            by_bucket_industry.setdefault((b, s.industry), set()).add(sid)
            by_bucket.setdefault(b, set()).add(sid)
        industries_by_size = {k: frozenset(v) for k, v in by_bucket_industry.items()}
        sizes = {k: frozenset(v) for k, v in by_bucket.items()}
        for sid, s in stocks.items():
            b = sid in large
            same = industries_by_size[(b, s.industry)]
            out[sid] = same if s.industry and len(same) >= cfg["min_industry_size"] else sizes[b]
        return out
    industries: dict[str, set[str]] = {}
    memberships: dict[str, dict[str, list[set[str]]]] = {"custom": {}, "industry": {}}
    for sid, stock in stocks.items():
        if stock.industry:
            industries.setdefault(stock.industry, set()).add(sid)
    for kind, members in groups.values():
        if kind not in memberships:
            continue
        active = members & ids
        for sid in active:
            memberships[kind].setdefault(sid, []).append(active)
    for sid, s in stocks.items():
        peers = {sid}.union(*memberships["custom"].get(sid, []))
        if len(peers) < cfg["min_peers"]:
            same_industry = industries.get(s.industry, set()) if s.industry else set()
            peers = {sid}.union(same_industry, *memberships["industry"].get(sid, []))
        out[sid] = frozenset(peers if len(peers) >= cfg["min_peers"] else {sid})
    return out


# ---------- 主流程 ----------

def _clean(x: Any) -> Any:
    if isinstance(x, (np.floating, float)):
        return None if math.isnan(float(x)) else round(float(x), 4)
    if isinstance(x, (np.integer,)):
        return int(x)
    if isinstance(x, np.bool_):
        return bool(x)
    return x


def score_universe(settings: Settings, stocks: dict[str, StockFrames],
                   groups: dict[str, tuple[str, set[str]]], as_of: date,
                   indicator_fn: Callable[[StockFrames, date, dict], dict[str, Indicator]] = compute_all,
                   *, explain: bool = True,
                   ) -> list[ScoreResult]:
    """回測可傳入快取指標，並以 explain=False 略過逐項說明，分數仍沿用同一公式。"""
    cfg = settings.scoring
    market_mode = settings.enabled("market_percentile")
    neutral = cfg["missing_value_score"]

    # 1. 指標原始值
    indicators: dict[str, dict[str, Indicator]] = {}
    current: dict[str, dict[str, float | None]] = {}
    insufficient: dict[str, str] = {}
    cutoff = pd.Timestamp(as_of)
    for sid, s in stocks.items():
        p = s.prices
        if len(p) and p.index.is_monotonic_increasing:
            end = p.index.searchsorted(cutoff, side="right")
        elif len(p):
            p = p[p.index <= cutoff]
            end = len(p)
        else:
            end = 0
        days = np.count_nonzero(pd.notna(p["close"].to_numpy(copy=False)[:end]))
        if days < cfg["min_history_days"]:
            insufficient[sid] = f"股價歷史 {end} 天，少於 {cfg['min_history_days']} 天"
            continue
        if not end or p.index[end - 1] != cutoff:
            insufficient[sid] = "當日沒有股價資料"
            continue
        ind = indicator_fn(s, as_of, cfg)
        indicators[sid] = ind
        current[sid] = {k: i.current(as_of, cfg["max_stale_days"][i.freq]) for k, i in ind.items()}

    peers = peer_sets(settings, {k: v for k, v in stocks.items() if k in indicators}, groups)

    # 2. 指標分數
    scored: dict[str, dict[str, dict]] = {}
    min_peers = 2 if market_mode else cfg["min_peers"]
    # 同一天、同一比較群組的指標只排序一次。市場模式的產業組與市值組共用同一個集合。
    peer_cache: dict[frozenset[str], dict[str, list[float]]] = {}
    for sid, ind in indicators.items():
        scored[sid] = {}
        members = peers[sid]
        ranked = peer_cache.setdefault(members, {})
        for key, (_dim, direction, method, _label) in SPEC.items():
            raw = current[sid].get(key)
            entry: dict[str, Any] = {"raw": raw, "self": None, "peer": None}
            if raw is not None:
                if method == "absolute":
                    entry["score"] = max(0.0, min(100.0, raw * 100))
                else:
                    if key not in ranked:
                        ranked[key] = sorted(v for p in members if (v := current[p].get(key)) is not None)
                    values = ranked[key]
                    if len(values) >= min_peers:
                        mid = (bisect_left(values, raw) + bisect_right(values, raw)) * 0.5
                        entry["peer"] = mid / len(values) * 100
                    if not market_mode:
                        entry["self"] = self_percentile(ind[key], as_of, cfg)
                    parts = [v for v in (entry["self"], entry["peer"]) if v is not None]
                    if parts:
                        base = sum(parts) / len(parts)
                        entry["score"] = base if direction > 0 else 100 - base
                if method == "revenue" and "score" in entry:
                    rc = cfg["revenue_components"]
                    extras = ind[key].extras
                    streak = min(extras.get("streak", 0) / rc["streak_cap_months"], 1) * 100
                    high = 100.0 if extras.get("new_high") else 0.0
                    entry["score"] = rc["yoy"] * entry["score"] + rc["streak"] * streak + rc["new_high"] * high
                    entry["streak"] = extras.get("streak")
                    entry["new_high"] = extras.get("new_high")
            if "score" not in entry:
                entry["score"] = float(neutral)
                entry["missing"] = True
            scored[sid][key] = entry

    # 3. 加權
    results: list[ScoreResult] = []
    small_cap_limit = cfg["small_cap"]["market_cap_threshold"]
    weight_cache: dict[tuple[str, str, bool], dict[str, float]] = {}
    quarter_end = as_of.month in (3, 6, 9, 12)
    for sid in stocks:
        if sid in insufficient:
            for h in HORIZONS:
                results.append(ScoreResult(sid, as_of, h, "insufficient_data",
                                           breakdown={"reason": insufficient[sid]}))
            continue
        cap = stocks[sid].market_cap
        small_cap = bool(cap) and cap < small_cap_limit
        for h in HORIZONS:
            dims: dict[str, float] = {}
            items = []
            for dim in DIMENSIONS:
                dim_weight = cfg["weights"][h][dim]
                cache_key = h, dim, small_cap
                if cache_key not in weight_cache:
                    weight_cache[cache_key] = indicator_weights(settings, h, dim, small_cap)
                weights = weight_cache[cache_key]
                dim_score = 0.0
                for key, w in weights.items():
                    e = scored[sid][key]
                    dim_score += w * e["score"]
                    if not explain:
                        continue
                    note = []
                    if not w:
                        note.append("回測無預測力，不計分")
                    elif e.get("missing"):
                        note.append("資料缺漏，以中性分計")
                    if key == "trust_net" and quarter_end:
                        note.append("季底作帳期")
                    if key in ("trust_net", "trust_holding") and small_cap and w:
                        note.append("中小型股，投信權重加成")
                    if key == "valuation_position" and not e.get("missing"):
                        note.append(f"以{indicators[sid][key].extras.get('basis', '本益比')}計")
                    if key == "pledge" and not e.get("missing"):
                        pledge = indicators[sid][key]
                        reported = pledge.history(as_of).index[-1].date()
                        pct = pledge.extras.get("pct_by_date", {}).get(reported)
                        if pct is not None:
                            note.append(f"質押 {pct:.1f}%（{reported} 出表）")
                    if key == "relative_strength" and not e.get("missing"):
                        note.append(f"相對{indicators[sid][key].extras.get('vs', '加權指數')}，不含最近一個月")
                    items.append({
                        "key": key,
                        "label": SPEC[key][3],
                        "dimension": dim,
                        "raw": _clean(e["raw"]),
                        "self_percentile": _clean(e["self"]),
                        "peer_percentile": _clean(e["peer"]),
                        "score": _clean(e["score"]),
                        "weight": _clean(w),
                        "dimension_weight": dim_weight,
                        "contribution": _clean(dim_weight * w * e["score"]),
                        **({"streak": e["streak"], "new_high": _clean(e["new_high"])} if "streak" in e else {}),
                        "note": "；".join(note) or None,
                    })
                for key in locked_indicators(settings, dim) if explain else ():
                    if horizon_skips(cfg, h, key):
                        continue
                    items.append({
                        "key": key, "label": SPEC[key][3], "dimension": dim, "raw": None,
                        "self_percentile": None, "peer_percentile": None, "score": None, "weight": 0,
                        "dimension_weight": dim_weight, "contribution": 0, "locked": True,
                        "note": "未解鎖：" + settings.unlock_hint(INDICATOR_FEATURES[key]),
                    })
                dims[dim] = round(dim_score, 2)
            total = round(sum(cfg["weights"][h][d] * dims[d] for d in DIMENSIONS), 2)
            breakdown = {
                "plan": settings.plan.name,
                "comparison": "market" if market_mode else "self+peer",
                "peers": sorted(peers[sid]),
                "dimensions": {d: {"score": dims[d], "weight": cfg["weights"][h][d]} for d in DIMENSIONS},
                "indicators": items,
            } if explain else {}
            results.append(ScoreResult(sid, as_of, h, "ok", total, dims, breakdown))
    return results


def reasons(breakdown: dict, n: int = 3) -> list[str]:
    """高分理由：對總分貢獻高於中性分最多的指標。"""
    items = [i for i in breakdown.get("indicators", [])
             if not i.get("locked") and i.get("score") is not None and not (i.get("note") or "").startswith("資料缺漏")]
    ranked = sorted(items, key=lambda i: i["dimension_weight"] * i["weight"] * (i["score"] - 50), reverse=True)
    out = []
    for i in ranked[:n]:
        if i["score"] < 60:
            break
        text = f"{i['label']} {i['score']:.0f} 分"
        if i["key"] == "revenue_growth":
            extra = []
            if i.get("streak"):
                extra.append(f"連 {i['streak']} 月年增")
            if i.get("new_high"):
                extra.append("創新高")
            if extra:
                text += f"（{'、'.join(extra)}）"
        out.append(text)
    return out


__all__ = ["DAILY", "SPEC", "ScoreResult", "indicator_weights", "percentile", "reasons", "score_universe"]
