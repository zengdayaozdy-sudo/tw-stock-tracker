"""回測的逐日訊號計畫：沿用正式引擎的函式，每天只用當天（含）以前已知的資料。

每個交易日 D（收盤後）：大盤燈號 → 三面向評分 → 族群強弱 → 流動性 → 名單 → 進場條件 → 參考價位。
與資金、持股有關的部分（張數、持股上限、族群上限）在模擬時處理（sim.py）。
預設不含消息面，僅 Finnhub 事件研究傳入當時可見的事件；處置／注意／全額交割沒有歷史資料，只用日均量過濾。
"""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass, field, replace
from datetime import date
from typing import Any

import pandas as pd

from engine.adjust import prices_as_of
from engine.config import Settings
from engine.filters.groups import group_strength, weak_group_flags
from engine.filters.market_light import compute_light
from engine.filters.rebound import breadth_frame, compute_rebound
from engine.scoring.finnhub import apply_events
from engine.scoring.indicators import Indicator, StockFrames, chips, fundamental, technical, valuation_at, valuation_bases
from engine.scoring.model import ScoreResult, score_universe
from engine.signals.entry import entry_triggers
from engine.signals.levels import Levels, compute_levels
from engine.signals.regime import market_regime
from engine.signals.selection import select

HORIZONS = ("short", "long")


@dataclass
class Candidate:
    stock_id: str
    horizons: list[str]
    score: float              # 入選週期中的最高總分（排序用）
    triggers: dict[str, dict]
    levels: Levels
    size_factor: float = 1.0  # 反彈單縮小部位
    regime: str = "normal"


@dataclass
class DayPlan:
    date: date
    light: str
    rebound: str | None = None
    regime: str = "normal"
    candidates: list[Candidate] = field(default_factory=list)
    blocked: dict[str, list[str]] = field(default_factory=dict)
    scores: dict[str, dict[str, Any]] = field(default_factory=dict)   # {stock_id: {horizon: {date, total}}}


class CachedIndicators:
    """技術及籌碼按日截取，基本面每次有新報表才重算。每日重新判斷估值基準。"""

    def __init__(self, frames: dict[str, StockFrames], cfg: dict):
        self.daily: dict[str, dict[str, Indicator]] = {}
        self.releases: dict[str, list[date]] = {}
        self.financials: dict[str, tuple[int, dict[str, Indicator]]] = {}
        self.bases: dict[str, tuple[Indicator, Indicator]] = {}
        for sid, f in frames.items():
            ind = technical(f.prices, cfg, f.benchmark)
            ind.update(chips(f.chips, f.prices, cfg, f.shares, f.pledge, f.pledge_history))
            self.daily[sid] = ind
            self.releases[sid] = (sorted(set(pd.to_datetime(f.financials["published_date"]).dropna().dt.date))
                                  if not f.financials.empty else [])
            if not f.valuations.empty:
                self.bases[sid] = valuation_bases(f.valuations)

    def __call__(self, stock: StockFrames, as_of: date, cfg: dict) -> dict[str, Indicator]:
        sid = stock.stock_id
        version = bisect_right(self.releases[sid], as_of)
        if sid not in self.financials or self.financials[sid][0] != version:
            # 只保留最近查詢的版本。倒序回播跨過公布日也要失效，避免看到未來資料。
            self.financials[sid] = (version, fundamental(stock.financials, stock.valuations, as_of, cfg))
        indicators = {**self.daily[sid], **self.financials[sid][1]}
        if sid in self.bases:
            indicators["valuation_position"] = valuation_at(self.bases[sid], as_of, cfg)
        return indicators


class Planner:
    def __init__(self, settings: Settings, frames: dict[str, StockFrames], groups: dict[str, tuple[str, set[str]]],
                 series: dict[str, list[tuple[date, float]]], shares: dict[str, float | None]):
        self.settings = settings
        self.frames = frames
        self.groups = groups
        self.series = series
        self.shares = shares
        self.indicators = CachedIndicators(frames, settings.scoring)
        # 每日評分結果快取（stock_id, horizon, total）：調參只改風控、濾網時不必重新評分（tune 指令）
        self._scores: dict[date, list[tuple[str, str, float]]] = {}
        self.closes = {sid: f.prices["close"].astype(float).dropna() for sid, f in frames.items()}
        self.quoted = {
            sid: (c * frames[sid].prices["quote_scale"].reindex(c.index)).round(10)
            if "quote_scale" in frames[sid].prices else c
            for sid, c in self.closes.items()
        }
        taiex = series.get("taiex") or []
        self.taiex = pd.Series({pd.Timestamp(d): v for d, v in taiex}, dtype=float).sort_index()
        # 反彈偵測：寬度指標只依過去資料滾動計算，整段歷史算一次
        rcfg = settings.filters.get("rebound") or {}
        self.rebound_cfg = rcfg if rcfg.get("enabled") else None
        if self.rebound_cfg:
            panel = pd.DataFrame(self.closes)
            self.breadth = breadth_frame(panel, rcfg["breadth_recovery"]["ma_days"])
            vols = pd.DataFrame({sid: f.prices["volume"].astype(float) for sid, f in frames.items()})
            self.volume = vols.sum(axis=1, min_count=1).dropna().sort_index()
            oi = series.get("foreign_tx_oi") or []
            self.foreign_oi = pd.Series({pd.Timestamp(d): v for d, v in oi}, dtype=float).sort_index()

    def retarget(self, settings: Settings) -> None:
        """換成另一組設定（評分與反彈寬度設定必須相同，評分快取才有效）。"""
        self.settings = settings

    def _frames_on(self, d: date) -> dict[str, StockFrames]:
        """市值依當天收盤 × 股數（股數為目前資料，屬近似）。"""
        out = {}
        cutoff = pd.Timestamp(d)
        for sid, f in self.frames.items():
            c = self.quoted[sid]
            cap = None
            if self.shares.get(sid) and not c.empty:
                if c.index.is_monotonic_increasing:
                    end = c.index.searchsorted(cutoff, side="right")
                else:
                    c = c[c.index <= cutoff]
                    end = len(c)
                if end:
                    cap = self.shares[sid] * float(c.iat[end - 1])
            out[sid] = replace(f, market_cap=cap)
        return out

    def day(self, d: date, impacts: dict[str, list[dict]] | None = None) -> DayPlan:
        s = self.settings
        light = compute_light(self.series, d, s.filters["market_light"])
        rebound = (compute_rebound(self.taiex, self.breadth, self.volume, self.foreign_oi, d, self.rebound_cfg)
                   if self.rebound_cfg else None)
        regime = market_regime(light.light, rebound.state if rebound else None, s.risk)
        plan = DayPlan(d, light.light, rebound.state if rebound else None, regime["mode"])

        scored = self._scores.get(d)
        if scored is None:
            frames = self._frames_on(d)
            results = score_universe(s, frames, self.groups, d, indicator_fn=self.indicators, explain=False)
            scored = [(r.stock_id, r.horizon, r.total) for r in results if r.status == "ok" and r.total is not None]
            self._scores[d] = scored
        totals = {h: {} for h in HORIZONS}
        blocks = {}
        for sid, horizon, total in scored:
            row = {"date": d.isoformat(), "total": total}
            if impacts and impacts.get(sid):
                result = ScoreResult(sid, d, horizon, total=total)
                apply_events(result, impacts[sid], s.scoring["finnhub"], d.isoformat())
                event = result.breakdown["finnhub"]
                row.update(total=result.total, finnhub=event)
                if event["block"]:
                    blocks[sid] = event["block"]
            totals[horizon][sid] = row["total"]
            plan.scores.setdefault(sid, {})[horizon] = row

        # 族群強弱（範圍：回測的全部股票）
        gcfg = s.filters["group_strength"]
        scope = set(self.frames)
        strength = group_strength(self.groups, scope, self.closes, self.taiex, totals[gcfg["score_horizon"]], d, gcfg)
        weak = {f["stock_id"]: f["reason"] for f in weak_group_flags(strength, scope)}

        # 只有入選且觸發買進條件的股票才需要計算 20 日均量。
        liq = s.risk["liquidity"]
        lot = s.risk["position"]["lot_size"]
        cutoff = pd.Timestamp(d)
        selected = {h: select(totals[h], self.groups, s.enabled("top_percent_list"), s.scoring) for h in HORIZONS}
        for sid in sorted(set(selected["short"]) | set(selected["long"])):
            f = self.frames[sid]
            triggers = entry_triggers(f.prices, f.chips, d, s.risk, f.benchmark, regime["entry_conditions"])
            if not triggers:
                continue
            reasons = list(blocks.get(sid, []))
            v = f.prices["volume"][f.prices.index <= cutoff].tail(20)
            if v.empty or float(v.mean()) / lot < liq["min_avg_volume_lots"]:
                reasons.append("流動性不足")
            if regime["mode"] == "blocked":
                reasons.append("大盤燈號偏空")
            if sid in weak:
                reasons.append(weak[sid])
            if reasons:
                plan.blocked[sid] = reasons
                continue
            levels = compute_levels(prices_as_of(f.prices, d), f.valuations, d, s.risk,
                                    bearish=regime["mode"] != "normal")
            if levels is None:
                continue
            horizons = [h for h in HORIZONS if sid in selected[h]]
            plan.candidates.append(Candidate(sid, horizons, max(totals[h][sid] for h in horizons), triggers, levels,
                                             regime["size_factor"], regime["mode"]))
        plan.candidates.sort(key=lambda c: (-c.score, c.stock_id))
        return plan
