"""還原股價：依除權息、分割、減資的參考價，把除權息日以前的價格乘上調整係數。

成交量不調整。最新一天的價格不變（訊號的參考價位仍是實際可下單的價格），歷史價格向後還原，
均線、突破、報酬計算不會被除權息缺口誤判為下跌。
"""

from __future__ import annotations

import math
from datetime import date

import pandas as pd

PRICE_COLS = ("open", "high", "low", "close")


def forward_prices(prices: pd.DataFrame, adjustments: list[tuple[date, float]]) -> pd.DataFrame:
    """回測專用。以首日為固定基準，每次除權息後才改變價格單位。

    若 100 元一拆二，當日原價 50、換算係數 0.5、連續價格 100。
    持有一個連續單位相當於當日兩股。成交量保留成交當日原始股數。
    """
    if prices.empty:
        return prices
    scale = pd.Series(1.0, index=prices.index)
    for day, ratio in sorted(adjustments):
        if prices.index[0] < pd.Timestamp(day) <= prices.index[-1]:
            if not math.isfinite(ratio) or ratio <= 0:
                raise ValueError(f"{day} 還原係數無效")
            scale.loc[pd.Timestamp(day):] *= ratio
    out = prices.copy()
    out["quote_scale"] = scale
    for col in PRICE_COLS:
        if col in prices:
            out[col] = prices[col] / scale
    return out


def prices_as_of(prices: pd.DataFrame, day: date) -> pd.DataFrame:
    """把連續序列換回訊號日報價單位，再套用台股跳動單位。"""
    if "quote_scale" not in prices:
        return prices
    history = prices.loc[:pd.Timestamp(day)]
    if history.empty:
        return history
    scale = float(history["quote_scale"].iloc[-1])
    if scale == 1:
        return history
    out = history.copy()
    for col in PRICE_COLS:
        if col in out:
            out[col] = (history[col] * scale).round(10)
    return out


def cumulative_factors(index: pd.DatetimeIndex, adjustments: list[tuple[date, float]]) -> pd.Series:
    """每個日期的累積係數：該日之後（不含當天以前已發生者）所有除權息係數相乘。"""
    factors = pd.Series(1.0, index=index)
    for d, f in adjustments:
        factors[index < pd.Timestamp(d)] *= f
    return factors


def adjust_prices(prices: pd.DataFrame, adjustments: list[tuple[date, float]] | None) -> pd.DataFrame:
    if prices.empty or not adjustments:
        return prices
    factors = cumulative_factors(prices.index, adjustments)
    out = prices.copy()
    for col in PRICE_COLS:
        if col in out:
            out[col] = out[col] * factors
    return out  # 成交量維持原始股數（除息係數接近 1，分割極少見）


def adjust_points(points: list[tuple[date, float]], adjustments: list[tuple[date, float]] | None):
    """時間序列（例如 0050 收盤）還原成含息報酬。"""
    if not points or not adjustments:
        return points
    idx = pd.DatetimeIndex([pd.Timestamp(d) for d, _ in points])
    factors = cumulative_factors(idx, adjustments)
    return [(d, v * float(f)) for (d, v), f in zip(points, factors, strict=True)]
