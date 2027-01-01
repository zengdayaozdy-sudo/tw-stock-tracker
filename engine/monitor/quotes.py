"""盤中即時報價。

證交所基本市況報導（mis.twse.com.tw，可能延遲數秒）。最近成交價 z 為「-」
（最近一次撮合沒有成交）時改用最佳買價，也就是當下實際賣得掉的價格。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from engine.config import TZ, Settings
from engine.sources.common import HttpClient, to_number

EXCHANGE_PREFIX = {"twse": "tse", "tpex": "otc"}


@dataclass
class Quote:
    stock_id: str
    price: float
    source: str          # last：最近成交價／bid：最佳買價
    time: datetime | None
    prev_close: float | None = None


def _first(levels: Any) -> float | None:
    """'2150.0000_2145.0000_' → 2150.0"""
    if not levels:
        return None
    return to_number(str(levels).split("_")[0])


def parse_quotes(payload: dict) -> dict[str, Quote]:
    out: dict[str, Quote] = {}
    for m in payload.get("msgArray") or []:
        sid = str(m.get("c") or "").strip()
        if not sid:
            continue
        last = to_number(m.get("z"))
        price, source = (last, "last") if last is not None and last > 0 else (_first(m.get("b")), "bid")
        if price is None or price <= 0:
            continue  # 沒有成交也沒有委買（例如暫停交易）
        # MIS 的 tlong 是 Unix 毫秒。單一檔時間異常時仍可解析同批其他股票。
        ts = str(m.get("tlong") or "").strip()
        when = datetime.fromtimestamp(int(ts) / 1000, TZ) if len(ts) == 13 and ts.isdecimal() else None
        out[sid] = Quote(sid, price, source, when, to_number(m.get("y")))
    return out


class TwseRealtimeQuotes:
    name = "twse"

    def __init__(self, settings: Settings, http: HttpClient):
        self.url = settings.sources["twse"]["endpoints"]["realtime"]
        self.batch = settings.notify["intraday"]["batch_size"]
        self.http = http

    def fetch(self, stocks: dict[str, str]) -> dict[str, Quote]:
        """stocks：{stock_id: market（twse／tpex）}。"""
        out: dict[str, Quote] = {}
        items = sorted(stocks.items())
        for i in range(0, len(items), self.batch):
            chunk = items[i:i + self.batch]
            channels = "|".join(f"{EXCHANGE_PREFIX.get(m, 'tse')}_{sid}.tw" for sid, m in chunk)
            payload = self.http.get_json(self.url, params={"ex_ch": channels, "json": 1, "delay": 0})
            if not isinstance(payload, dict) or payload.get("rtcode") not in (None, "0000"):
                raise RuntimeError(f"證交所即時行情回傳異常：{str(payload)[:200]}")
            out.update(parse_quotes(payload))
        return out


def create_quotes(settings: Settings, http: HttpClient) -> TwseRealtimeQuotes:
    return TwseRealtimeQuotes(settings, http)
