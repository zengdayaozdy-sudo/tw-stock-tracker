"""三面向指標的原始值計算。

每個指標都回傳完整的歷史序列（index 為日期），方便和自身歷史比較百分位。
基本面序列以「公布日」為索引，計算前先剔除 as_of 之後才公布的資料，避免偷看未來。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from functools import cached_property, lru_cache
from typing import Any

import numpy as np
import pandas as pd

DAILY, MONTHLY, QUARTERLY = "daily", "monthly", "quarterly"

# 財報指標別名，保留舊資料與公開資訊觀測站的欄位相容性
METRIC_KEYS = {
    "eps": ("EPS",),
    "revenue": ("Revenue", "OperatingRevenue"),
    "gross_profit": ("GrossProfit",),
    "operating_income": ("OperatingIncome",),
    # 金融業舊季報的科目用單數。母公司權益及綜合損益均不能代替稅後淨利。
    "net_income": ("IncomeAfterTaxes", "IncomeAfterTax"),
    "equity": ("Equity", "TotalEquity"),  # 股東權益金額，不能用母公司權益占比替代
    "liabilities": ("Liabilities", "TotalLiabilities"),
    "assets": ("TotalAssets",),
    "inventories": ("Inventories",),
    "cogs": ("CostOfGoodsSold", "OperatingCosts"),
    "contract_liabilities": ("ContractLiabilitiesCurrent", "ContractLiabilities", "CurrentContractLiabilities"),
}


@lru_cache(maxsize=8192)
def _ticks(day: date | pd.Timestamp, unit: str) -> int:
    """同一評分日由所有股票共用，依各序列實際使用的秒、毫秒、微秒或奈秒換算。"""
    return int(pd.Timestamp(day).as_unit(unit).asm8.view(np.int64))


@dataclass
class Indicator:
    series: pd.Series
    freq: str
    extras: dict[str, Any] = field(default_factory=dict)

    @cached_property
    def _valid(self) -> pd.Series:
        # 每個 Indicator 對應一份固定資料。整段回測共用同一份按日期排序的有效觀測。
        s = self.series.replace([np.inf, -np.inf], np.nan).dropna()
        return s if s.index.is_monotonic_increasing else s.sort_index(kind="stable")

    @cached_property
    def _values(self) -> np.ndarray:
        return self._valid.to_numpy(dtype=float, copy=False)

    @cached_property
    def _times(self) -> tuple[np.ndarray, str, int] | None:
        # 日線和公告日共用已排序的時間索引。特殊日期或時區沿用 pandas 的比較。
        index = self._valid.index
        if not isinstance(index, pd.DatetimeIndex) or index.tz is not None or index.hasnans:
            return None
        per_day = np.timedelta64(1, "D") // np.timedelta64(1, index.unit)
        return index.asi8, index.unit, int(per_day)

    def _window(self, as_of: date, after: pd.Timestamp | None) -> slice:
        if self._times is not None and not getattr(as_of, "tzinfo", None) and not getattr(after, "tzinfo", None):
            stamps, unit, _ = self._times
            lo = stamps.searchsorted(_ticks(after, unit), side="right") if after is not None else 0
            return slice(lo, stamps.searchsorted(_ticks(as_of, unit), side="right"))
        s = self._valid
        if s.empty:
            return slice(0, 0)
        lo = s.index.searchsorted(after, side="right") if after is not None else 0
        return slice(lo, s.index.searchsorted(pd.Timestamp(as_of), side="right"))

    def history(self, as_of: date, *, after: pd.Timestamp | None = None) -> pd.Series:
        return self._valid.iloc[self._window(as_of, after)]

    def history_values(self, as_of: date, *, after: pd.Timestamp | None = None) -> np.ndarray:
        """回測只讀取數值，和 history 共用相同的日期邊界。"""
        return self._values[self._window(as_of, after)]

    def current(self, as_of: date, max_stale_days: int | None = None) -> float | None:
        if self._times is not None and not getattr(as_of, "tzinfo", None):
            stamps, unit, per_day = self._times
            if not len(stamps):
                return None
            now = _ticks(as_of, unit)
            i = stamps.searchsorted(now, side="right") - 1
            # 保留原本按完整日數判斷逾期的邊界，避免遇到盤中時間多算一天。
            if i < 0 or (max_stale_days is not None and now - int(stamps[i]) >= (max_stale_days + 1) * per_day):
                return None
            return float(self._values[i])
        s = self._valid
        if s.empty:
            return None
        as_of = pd.Timestamp(as_of)
        i = s.index.searchsorted(as_of, side="right") - 1
        if i < 0 or (max_stale_days is not None and (as_of - s.index[i]).days > max_stale_days):
            return None
        return float(self._values[i])


def _empty(freq: str) -> Indicator:
    return Indicator(pd.Series(dtype=float, index=pd.DatetimeIndex([])), freq)


# ---------- 技術面 ----------

def rsi(close: pd.Series, n: int) -> pd.Series:
    delta = close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
    out = 100 - 100 / (1 + gain / loss)
    out = out.where(loss != 0, np.where(gain > 0, 100.0, 50.0))
    return out.where(gain.notna())


def kd_k(high: pd.Series, low: pd.Series, close: pd.Series, n: int) -> pd.Series:
    lo, hi = low.rolling(n, min_periods=n).min(), high.rolling(n, min_periods=n).max()
    rsv = ((close - lo) / (hi - lo)).where(hi > lo, 0.5) * 100
    return rsv.ewm(alpha=1 / 3, adjust=False).mean().where(lo.notna())


def macd_hist(close: pd.Series, fast: int, slow: int, signal: int) -> pd.Series:
    macd = close.ewm(span=fast, adjust=False).mean() - close.ewm(span=slow, adjust=False).mean()
    hist = macd - macd.ewm(span=signal, adjust=False).mean()
    return (hist / close * 100).where(close.expanding().count() >= slow)


def relative_strength(close: pd.Series, benchmark: pd.Series | None, lookback: int, skip: int) -> pd.Series:
    """中期相對強弱：近 lookback 個交易日（排除最近 skip 日）報酬減去大盤同期報酬。

    排除最近一個月是動能研究的慣例（最近一個月常有短期反轉）。沒有大盤資料時只用自身報酬。
    """
    own = close.shift(skip) / close.shift(skip + lookback) - 1
    if benchmark is None or benchmark.empty:
        return own
    b = benchmark.sort_index().reindex(close.index.union(benchmark.index)).ffill().reindex(close.index)
    return own - (b.shift(skip) / b.shift(skip + lookback) - 1)


def technical(prices: pd.DataFrame, cfg: dict, benchmark: pd.Series | None = None) -> dict[str, Indicator]:
    if prices.empty:
        return {k: _empty(DAILY) for k in ("ma_alignment", "momentum", "volume_ratio", "breakout", "relative_strength")}
    p = prices.sort_index()
    close, high, low = p["close"], p["high"].fillna(p["close"]), p["low"].fillna(p["close"])
    volume = p["volume"].fillna(0)
    params = cfg["params"]

    ma = {n: close.rolling(n, min_periods=n).mean() for n in (5, 20, 60, 240)}
    conditions = pd.concat(
        [close > ma[60], close > ma[240], ma[5] > ma[20], ma[20] > ma[60], ma[60] > ma[240]], axis=1
    )
    alignment = conditions.mean(axis=1).where(ma[240].notna())

    kind = cfg["momentum_indicator"]
    if kind == "kd":
        momentum = kd_k(high, low, close, params["kd_period"])
    elif kind == "macd":
        momentum = macd_hist(close, *params["macd"])
    else:
        momentum = rsi(close, params["rsi_period"])

    # 帶量上漲為正、帶量下跌為負
    avg20 = volume.shift(1).rolling(20, min_periods=20).mean()
    ratio = (volume / avg20).where(avg20 > 0)
    volume_signal = (ratio - 1) * np.sign(close.diff())

    # 相對前 20 日高低區間的位置：>1 為突破、<0 為跌破
    hi20 = high.shift(1).rolling(20, min_periods=20).max()
    lo20 = low.shift(1).rolling(20, min_periods=20).min()
    breakout = ((close - lo20) / (hi20 - lo20)).where(hi20 > lo20)

    return {
        "ma_alignment": Indicator(alignment, DAILY, {"ma60": ma[60], "ma240": ma[240]}),
        "momentum": Indicator(momentum, DAILY, {"kind": kind}),
        "volume_ratio": Indicator(volume_signal, DAILY),
        "breakout": Indicator(breakout, DAILY),
        "relative_strength": Indicator(
            relative_strength(close, benchmark, params.get("rs_lookback_days", 120), params.get("rs_skip_days", 20)),
            DAILY, {"vs": "加權指數" if benchmark is not None and not benchmark.empty else "自身"}),
    }


# ---------- 籌碼面 ----------

def pledge_value(pct: float) -> float:
    """董監質押比換成 0–0.5：30% 以下視為正常（中性 50 分），超過後逐步扣分，80% 以上 0 分。"""
    return 0.5 if pct < 30 else max(0.0, 0.5 - (pct - 30) / 100)


def _released_holdings(observed: pd.Series, trading_days: pd.DatetimeIndex) -> pd.Series:
    """集保週檔只從資料日之後的下一個有行情日生效，保留僅辦理結算的週末。"""
    values = observed.dropna().sort_index()
    values = values.loc[values.index >= trading_days[0]]
    slots = trading_days.searchsorted(values.index, side="right")
    valid = slots < len(trading_days)
    next_days = trading_days.take(slots[valid])
    # 停牌太久的舊週檔不可在復牌時當作新資料。
    timely = (next_days - values.index[valid]).days <= 14
    aligned = pd.Series(values.to_numpy()[valid][timely], index=next_days[timely], dtype=float)
    return aligned[~aligned.index.duplicated(keep="last")].reindex(trading_days).ffill(limit=10)


def chips(chips_df: pd.DataFrame, prices: pd.DataFrame, cfg: dict, shares: float | None = None,
          pledge: tuple[date, float] | None = None,
          pledge_history: tuple[tuple[date, float], ...] = ()) -> dict[str, Indicator]:
    keys = ("foreign_net", "trust_net", "foreign_holding_change", "margin", "major_holders", "broker_branches",
            "trust_holding", "securities_lending")
    # 月報有多期資料時按出表日截取。主檔僅補入月報沒有記載的較新快照。
    ratios = dict(pledge_history)
    if pledge and pledge[0] is not None and pledge[1] is not None:
        if not ratios or pledge[0] > max(ratios):
            ratios[pledge[0]] = float(pledge[1])
    frequency = MONTHLY if pledge_history else QUARTERLY
    pledge_ind = _empty(frequency)
    if ratios:
        dates = sorted(ratios)
        pledge_ind = Indicator(pd.Series([pledge_value(ratios[d]) for d in dates], index=pd.DatetimeIndex(dates)),
                               frequency, {"pct_by_date": ratios})
    if prices.empty or chips_df.empty:
        return {**{k: _empty(DAILY) for k in keys}, "pledge": pledge_ind}
    params = cfg["params"]
    c = chips_df.sort_index().reindex(prices.index)
    avg_volume = prices["volume"].rolling(20, min_periods=10).mean()
    n = params["chips_net_days"]

    def net(col: str) -> pd.Series:
        s = c[col].rolling(n, min_periods=max(1, n - 2)).sum()
        return (s / avg_volume).where(avg_volume > 0)

    holding = c["foreign_holding_pct"].ffill(limit=10)
    margin = c["margin_balance"].ffill(limit=3)
    major = _released_holdings(chips_df["major_holder_pct"], prices.index)
    m = params["margin_change_days"]
    branches = c["branches"].map(lambda b: (b or {}).get("concentration") if isinstance(b, dict) else np.nan)

    # 投信近 N 日累計買超佔股本（%）：投信持股比率的近似
    trust_days = params.get("trust_holding_days", 60)
    trust_cum = c["trust_net"].fillna(0).rolling(trust_days, min_periods=int(trust_days * 0.6)).sum()
    trust_holding = (trust_cum / shares * 100) if shares else pd.Series(np.nan, index=c.index)
    # 借券賣出餘額近 N 日增減，相對 20 日均量
    sbl_col = c["sbl_balance"] if "sbl_balance" in c else pd.Series(np.nan, index=c.index)
    sbl = pd.to_numeric(sbl_col, errors="coerce").ffill(limit=3)
    k = params.get("sbl_change_days", 5)
    sbl_change = ((sbl - sbl.shift(k)) / avg_volume).where(avg_volume > 0)

    return {
        "trust_holding": Indicator(trust_holding, DAILY),
        "securities_lending": Indicator(sbl_change, DAILY),
        "pledge": pledge_ind,
        "foreign_net": Indicator(net("foreign_net"), DAILY),
        "trust_net": Indicator(net("trust_net"), DAILY),
        "foreign_holding_change": Indicator(holding - holding.shift(params["holding_change_days"]), DAILY),
        "margin": Indicator((margin / margin.shift(m) - 1).where(margin.shift(m) > 0), DAILY),
        "major_holders": Indicator(major - major.shift(20), DAILY),
        "broker_branches": Indicator(pd.to_numeric(branches, errors="coerce"), DAILY),
    }


# ---------- 基本面 ----------

def _metric(metrics: dict, name: str) -> float | None:
    for key in METRIC_KEYS[name]:
        v = metrics.get(key)
        if v is not None and not (isinstance(v, float) and np.isnan(v)):
            return float(v)
    return None


def _shift_period(period: str, years: int) -> str:
    if "Q" in period:
        y, q = period.split("Q")
        return f"{int(y) + years}Q{q}"
    y, m = period.split("-")
    return f"{int(y) + years}-{m}"


def _by_publish(values: dict[str, float], published: dict[str, pd.Timestamp]) -> pd.Series:
    items = [(published[p], v) for p, v in sorted(values.items()) if v is not None and np.isfinite(v)]
    s = pd.Series([v for _, v in items], index=pd.DatetimeIndex([d for d, _ in items]), dtype=float)
    return s[~s.index.duplicated(keep="last")].sort_index()


def _growth(cur: float | None, prev: float | None) -> float | None:
    if cur is None or prev is None or prev == 0:
        return None
    return (cur - prev) / abs(prev)


def valuation_bases(valuations: pd.DataFrame) -> tuple[Indicator, Indicator]:
    v = valuations.sort_index()
    return (Indicator(v["pe"].where(v["pe"] > 0), DAILY, {"basis": "本益比"}),
            Indicator(v["pb"].where(v["pb"] > 0), DAILY, {"basis": "股價淨值比"}))


def valuation_at(bases: tuple[Indicator, Indicator], as_of: date, cfg: dict) -> Indicator:
    pe, pb = bases
    return pe if pe.current(as_of, cfg["max_stale_days"][DAILY]) is not None else pb


def fundamental(financials: pd.DataFrame, valuations: pd.DataFrame, as_of: date, cfg: dict) -> dict[str, Indicator]:
    out: dict[str, Indicator] = {
        k: _empty(QUARTERLY) for k in ("eps_growth", "margin_trend", "roe", "balance_sheet",
                                       "earnings_surprise", "order_backlog")
    }
    out["revenue_growth"] = _empty(MONTHLY)
    out["revenue_acceleration"] = _empty(MONTHLY)
    out["analyst_revision"] = _empty(MONTHLY)  # 需付費資料源，目前沒有資料
    ttm_growth = pd.Series(dtype=float, index=pd.DatetimeIndex([]))

    fin = financials
    if not fin.empty:
        fin = fin[pd.to_datetime(fin["published_date"]) <= pd.Timestamp(as_of)]  # 不偷看未來

    # 月營收
    months = fin[fin["period_type"] == "month"] if not fin.empty else fin
    if not months.empty:
        rev = {r.period: (r.metrics or {}).get("revenue") for r in months.itertuples()}
        rev = {p: float(v) for p, v in rev.items() if v is not None}
        pub = {r.period: pd.Timestamp(r.published_date) for r in months.itertuples()}
        periods = sorted(rev)
        yoy = {p: _growth(rev[p], rev.get(_shift_period(p, -1))) for p in periods}
        yoy_list = [(p, yoy[p]) for p in periods if yoy[p] is not None]
        yoy3 = {}
        for i, (p, _) in enumerate(yoy_list):
            window = [v for _, v in yoy_list[max(0, i - 2): i + 1]]
            if len(window) >= 2:
                yoy3[p] = float(np.mean(window))
        streak = 0
        for p in reversed(periods):
            if yoy.get(p) is not None and yoy[p] > 0:
                streak += 1
            else:
                break
        lookback = cfg["revenue_components"]["new_high_lookback_months"]
        prior = [rev[p] for p in periods[-lookback - 1: -1]]
        new_high = bool(periods) and len(prior) >= lookback and rev[periods[-1]] >= max(prior)
        out["revenue_growth"] = Indicator(
            _by_publish(yoy3, pub), MONTHLY,
            {"streak": streak, "new_high": new_high, "latest_period": periods[-1] if periods else None},
        )
        # 營收成長加速：近 3 個月平均年增率減去近 12 個月平均年增率（拿不到分析師預估時最接近「上修」的訊號）
        accel = {}
        for i, (p, _) in enumerate(yoy_list):
            last12 = [v for _, v in yoy_list[max(0, i - 11): i + 1]]
            if len(last12) >= 9 and p in yoy3:
                accel[p] = yoy3[p] - float(np.mean(last12))
        out["revenue_acceleration"] = Indicator(_by_publish(accel, pub), MONTHLY)

    # 季報
    quarters = fin[fin["period_type"] == "quarter"] if not fin.empty else fin
    if not quarters.empty:
        q = {r.period: (r.metrics or {}) for r in quarters.itertuples()}
        pub = {r.period: pd.Timestamp(r.published_date) for r in quarters.itertuples()}
        periods = sorted(q)
        get = {name: {p: _metric(q[p], name) for p in periods} for name in METRIC_KEYS}

        def ratio(num: str, den: str, p: str) -> float | None:
            a, b = get[num][p], get[den][p]
            return None if a is None or not b else a / b * 100

        def prev_q(p: str, n: int) -> str:
            y, qn = int(p[:4]), int(p[-1])
            idx = y * 4 + qn - 1 - n
            return f"{idx // 4}Q{idx % 4 + 1}"

        eps_growth, margin_trend, roe, debt = {}, {}, {}, {}
        for p in periods:
            py = _shift_period(p, -1)
            eps_growth[p] = _growth(get["eps"][p], get["eps"].get(py))
            if py in q:
                parts = [
                    (ratio(a, "revenue", p), ratio(a, "revenue", py)) for a in ("gross_profit", "operating_income")
                ]
                diffs = [x - y for x, y in parts if x is not None and y is not None]
                margin_trend[p] = sum(diffs) if diffs else None
            incomes = [get["net_income"].get(prev_q(p, n)) for n in range(4)]
            if None not in incomes and get["equity"][p]:
                roe[p] = sum(incomes) / get["equity"][p] * 100
            debt[p] = ratio("liabilities", "assets", p)
        # 財報驚喜（標準化未預期盈餘 SUE）：EPS 年增差額相對過去 8 季差額的波動
        diff = {p: (get["eps"][p] - get["eps"][_shift_period(p, -1)])
                for p in periods if get["eps"][p] is not None and get["eps"].get(_shift_period(p, -1)) is not None}
        dps = sorted(diff)
        sue = {}
        for i, p in enumerate(dps):
            past = [diff[x] for x in dps[max(0, i - 8): i]]
            sd = float(np.std(past, ddof=1)) if len(past) >= 4 else 0.0
            if sd > 0:
                sue[p] = diff[p] / sd
        out["earnings_surprise"] = Indicator(_by_publish(sue, pub), QUARTERLY)

        # 近四季 EPS 年增率（本益成長比用）
        ttm = {}
        for p in periods:
            vals = [get["eps"].get(prev_q(p, n)) for n in range(4)]
            if None not in vals:
                ttm[p] = sum(vals)
        growth = {p: (ttm[p] / ttm[prev_q(p, 4)] - 1) for p in ttm
                  if prev_q(p, 4) in ttm and ttm[prev_q(p, 4)] > 0}
        ttm_growth = _by_publish(growth, pub)

        # 存貨天數年變化（越短越好）＋合約負債年增率（訂單領先指標，有揭露才計入）
        backlog = {}
        for p in periods:
            py = _shift_period(p, -1)
            if py not in q:
                continue
            parts = []
            inv, cogs = get["inventories"][p], get["cogs"][p]
            inv_y, cogs_y = get["inventories"].get(py), get["cogs"].get(py)
            if inv and cogs and inv_y and cogs_y and cogs > 0 and cogs_y > 0:
                parts.append(-((inv / cogs) / (inv_y / cogs_y) - 1))
            cl, cl_y = get["contract_liabilities"][p], get["contract_liabilities"].get(py)
            if cl is not None and cl_y and cl_y > 0:
                parts.append(max(-1.0, min(1.0, cl / cl_y - 1)))
            if parts:
                backlog[p] = float(np.mean(parts))
        out["order_backlog"] = Indicator(_by_publish(backlog, pub), QUARTERLY)

        out["eps_growth"] = Indicator(_by_publish(eps_growth, pub), QUARTERLY)
        out["margin_trend"] = Indicator(_by_publish(margin_trend, pub), QUARTERLY)
        out["roe"] = Indicator(_by_publish(roe, pub), QUARTERLY)
        out["balance_sheet"] = Indicator(_by_publish(debt, pub), QUARTERLY)

    # 估值（每日）：本益比為負或缺值時改用股價淨值比
    if valuations.empty:
        out["valuation_position"] = _empty(DAILY)
        out["dividend"] = _empty(DAILY)
        out["peg"] = _empty(DAILY)
    else:
        v = valuations.sort_index()
        bases = valuation_bases(v)
        pe = bases[0].series
        out["valuation_position"] = valuation_at(bases, as_of, cfg)
        out["dividend"] = Indicator(v["dividend_yield"], DAILY)
        # 本益成長比：本益比 ÷ 近四季 EPS 年增率（%）；成長為負或太小時不計
        if ttm_growth.empty:
            out["peg"] = _empty(DAILY)
        else:
            g = ttm_growth.reindex(pe.index.union(ttm_growth.index)).ffill().reindex(pe.index)
            out["peg"] = Indicator((pe / (g * 100)).where(g > 0.02), DAILY)
    return out


def compute_all(stock: StockFrames, as_of: date, cfg: dict) -> dict[str, Indicator]:
    result: dict[str, Indicator] = {}
    result.update(technical(stock.prices, cfg, stock.benchmark))
    result.update(chips(stock.chips, stock.prices, cfg, stock.shares, stock.pledge, stock.pledge_history))
    result.update(fundamental(stock.financials, stock.valuations, as_of, cfg))
    return result


@dataclass
class StockFrames:
    stock_id: str
    prices: pd.DataFrame       # index 日期；open high low close volume
    chips: pd.DataFrame        # index 日期；chips 資料表欄位
    valuations: pd.DataFrame   # index 日期；pe pb dividend_yield
    financials: pd.DataFrame   # period_type period published_date metrics
    industry: str | None = None
    market_cap: float | None = None
    benchmark: pd.Series | None = None          # 加權指數收盤（相對強弱用）
    shares: float | None = None                 # 發行股數（投信持股比用）
    pledge: tuple[date, float] | None = None    # （資料日期, 董監質押比 %）
    pledge_history: tuple[tuple[date, float], ...] = ()  # 各月實際出表日與董監質押比 %
