"""只有一般行情存在且確實掛牌的股票需要零股日報。"""

from datetime import date, timedelta
from types import SimpleNamespace

import pandas as pd
import pytest

from engine.backtest.odd_lots import load_odd_quotes
from engine.odd_history import fill, gaps, insert_missing
from engine.repository import Repository
from engine.sources.common import SourceError

DAY = date(2026, 12, 31)
IDS = ["1101", "1102", "3101"]


@pytest.fixture
def repo(conn):
    repo = Repository(conn)
    repo.upsert_stocks([dict(stock_id=s, name=s, market="twse" if s.startswith("1") else "tpex",
                             listed_date=DAY if s == "1102" else DAY - timedelta(days=100)) for s in IDS])
    repo.upsert("daily_prices", [dict(stock_id=s, date=DAY - timedelta(days=i), close=10, volume=1000)
                                 for s in IDS for i in range(2)])
    return repo


def quotes(market, day):
    return [dict(stock_id=s, date=day, open=10, high=11, low=9, close=10, volume=120, trades=3, turnover=1200)
            for s in IDS + ["6000"]]


def test_only_needed_instruments_no_duplicate_fetch_or_replacement(repo):
    prev = DAY - timedelta(days=1)
    warnings = []
    none = dict(stock_id="1101", date=DAY, open=None, high=None, low=None, close=None, volume=0, trades=0, turnover=0)
    assert insert_missing(repo, [none]) == 1
    assert insert_missing(repo, [quotes("twse", DAY)[0]]) == 0
    assert gaps(repo, IDS, prev, DAY)[prev, "twse"] == {"1101"}
    ex = SimpleNamespace(odd_lots=quotes)
    result = fill(repo, ex, IDS, prev, DAY, warnings, limit=2)
    assert result == {"odd_lots": 2, "odd_lot_requests": 2, "odd_lot_pending": 2}
    assert fill(repo, ex, IDS, prev, DAY, warnings, commit_batches=True)["odd_lots"] == 2
    assert not fill(repo, None, IDS, prev, DAY, warnings)["odd_lot_requests"] and not warnings
    assert repo.conn.execute("SELECT count(*),sum(volume) FROM odd_lot_prices").fetchone() == (5, 480)
    assert repo.conn.execute("SELECT count(*) FROM daily_prices").fetchone() == (6,)


def test_refused_market_stops_other_market_continues(repo):
    calls = []
    warnings = []

    def query(market, day):
        calls.append(market)
        if market == "twse":
            raise SourceError("HTTP 429")
        return quotes(market, day)

    result = fill(repo, SimpleNamespace(odd_lots=query), IDS, DAY - timedelta(days=1), DAY, warnings)
    assert result == {"odd_lots": 2, "odd_lot_requests": 3, "odd_lot_pending": 3}
    assert calls.count("twse") == 1 and len(warnings) == 1


def test_no_stale_date_or_unrequested_stock(repo):
    warnings = []
    ex = SimpleNamespace(odd_lots=lambda market, day: quotes(market, day - timedelta(days=1)))
    result = fill(repo, ex, IDS[:2], DAY, DAY, warnings)
    assert result["odd_lots"] == 0 and result["odd_lot_pending"] == 2 and warnings
    assert not fill(repo, None, IDS, DAY, DAY, [], max_seconds=0)["odd_lot_requests"]
    assert not gaps(repo, [], DAY, DAY)
    assert not gaps(repo, IDS, date(2019, 1, 1), date(2019, 12, 31))


def test_only_in_window_quotes_and_zero_trades_affect_coverage_and_version(repo):
    prev = DAY - timedelta(days=1)
    days = pd.DatetimeIndex([prev, DAY])
    frame = SimpleNamespace(prices=pd.DataFrame(index=days))
    ctx = SimpleNamespace(calendar=days[:1], frames={sid: frame for sid in IDS[:2]})
    insert_missing(repo, quotes("twse", prev)[:1])
    first, status = load_odd_quotes(repo.conn, ctx)
    assert (status["available"], status["expected"], status["zero_volume"]) == (1, 2, 0)
    assert first["1101", prev].volume == 120
    insert_missing(repo, quotes("twse", DAY)[:2])
    assert load_odd_quotes(repo.conn, ctx) == (first, status)
    insert_missing(repo, [dict(stock_id="1102", date=prev, open=None, high=None, low=None,
                               close=None, volume=0, trades=0, turnover=0)])
    rows, updated = load_odd_quotes(repo.conn, ctx)
    assert updated["available"] == 2 and updated["zero_volume"] == 1
    assert updated["fingerprint"] != status["fingerprint"] and rows["1102", prev].open is None
