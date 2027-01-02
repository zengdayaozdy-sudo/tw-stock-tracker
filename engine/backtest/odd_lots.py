"""比較一般交易與盤中零股的成交假設。選股、收盤估值及出場訊號仍用一般行情。"""

from __future__ import annotations

import hashlib
from collections import Counter
from datetime import date
from typing import NamedTuple

import backtrader as bt


class OddQuote(NamedTuple):
    open: float | None
    high: float | None
    low: float | None
    close: float | None
    volume: int


OddQuotes = dict[tuple[str, date], OddQuote]


def load_odd_quotes(conn, ctx) -> tuple[OddQuotes, dict]:
    """讀取與一般行情相同的回測日期。缺價和官方零成交分開計數。"""
    days = set(ctx.calendar.date)
    eligible = {(sid, d) for sid, frame in ctx.frames.items() for d in frame.prices.index.date if d in days}
    quotes = {}
    digest = hashlib.sha256()
    zero = 0
    if eligible:
        with conn.cursor() as cur:
            cur.execute("SELECT stock_id, date, open, high, low, close, volume FROM odd_lot_prices "
                        "WHERE stock_id = ANY(%s) AND date BETWEEN %s AND %s ORDER BY stock_id,date",
                        (list(ctx.frames), min(days), max(days)))
            for sid, day, op, high, low, close, volume in cur:
                if (sid, day) not in eligible:
                    continue
                quote = OddQuote(*(float(v) if v is not None else None for v in (op, high, low, close)), volume)
                quotes[sid, day] = quote
                zero += volume == 0
                digest.update(f"{sid}/{day}/{quote}\n".encode())
    return quotes, {"expected": len(eligible), "available": len(quotes), "zero_volume": zero,
                    "fingerprint": digest.hexdigest()[:16]}


class OddLotBroker(bt.brokers.BackBroker):
    """以買進時的交易單位區分持倉，保留原本的委託期限、成本與滑價規則。"""

    params = (("quotes", None), ("lot_size", 1000))

    def __init__(self):
        super().__init__()
        self.odd_positions: set[str] = set()
        self.odd_stats = Counter()

    def _try_exec(self, order):
        data = order.data
        sid = data._name
        buy = order.isbuy()
        odd = 0 < order.info.get("quoted_shares", 0) < self.p.lot_size if buy else sid in self.odd_positions
        if not odd:
            return super()._try_exec(order)

        # 停牌及除權息跨日買單沿用原限制。不可拿一般交易的補值成交。
        scale = data.quote_scale[0]
        if data.volume[0] <= 0 or (buy and order.info.get("quote_scale", 1) != scale):
            return
        self.odd_stats["buy_attempts" if buy else "sell_attempts"] += 1
        q = self.p.quotes.get((sid, data.datetime.date(0)))
        if q is None:
            self.odd_stats["missing"] += 1
            return
        if not q.volume:
            self.odd_stats["no_volume"] += 1
            return
        if abs(order.executed.remsize) / scale > q.volume + 1e-7:
            self.odd_stats["insufficient_volume"] += 1
            return

        # 日行情無法還原逐筆排隊。以首筆、最高、最低價模擬限價及觸價，
        # 若整日成交量不足以全部成交則略過，不假設有部分成交。
        op, high, low, close = q.open / scale, q.high / scale, q.low / scale, q.close / scale
        if order.exectype == bt.Order.Limit:
            self._try_exec_limit(order, op, high, low, order.created.price)
        elif order.exectype == bt.Order.Market:
            self._try_exec_market(order, op, high, low)
        elif order.exectype == bt.Order.Stop:
            self._try_exec_stop(order, op, high, low, order.created.price, close)
        else:
            raise ValueError("零股回測未支援此委託類型")
        if order.status == bt.Order.Completed:
            if buy:
                self.odd_positions.add(sid)
                self.odd_stats["bought"] += 1
            else:
                self.odd_positions.discard(sid)
                self.odd_stats["sold"] += 1
