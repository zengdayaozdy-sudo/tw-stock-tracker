"""驗證集保歷史的使用時點、歸檔核對與董監質押缺值保護。"""

from datetime import date

import numpy as np
import pandas as pd
import pytest

from engine.config import load_settings
from engine.holder_history import update_holders
from engine.repository import Repository
from engine.scoring.indicators import chips
from engine.sources.common import SourceError
from engine.sources.exchanges import ExchangeClient
from engine.sources.tdcc import HEADER, parse_distribution

LATEST = date(2026, 12, 31)
HOLIDAY_WEEK = date(2026, 12, 24)
PREVIOUS = date(2026, 12, 18)


def _report(d, pct=43):
    text = ["\ufeff" + ",".join(HEADER)]
    for code, last in [("2330", pct), ("6488", 11)]:
        for level, value in [(12, 2.5), (13, 3), (14, 1.5), (15, last), (16, 0), (17, 100)]:
            text.append(f"{d:%Y%m%d},{code} ,{level},1,1,{value}")
    return "\n".join(text)


class Reports:
    def __init__(self):
        self.files = {LATEST: _report(LATEST), HOLIDAY_WEEK: _report(HOLIDAY_WEEK, 44),
                      PREVIOUS: _report(PREVIOUS, 45)}
        self.lookups = []

    def get_text(self, url):
        return _report(LATEST)

    def get_bytes(self, url):
        d = date.fromisoformat(url.rsplit("/", 1)[-1].removesuffix(".csv"))
        self.lookups.append(d)
        return self.files[d].encode()


@pytest.fixture()
def history(conn):
    repo = Repository(conn)
    repo.upsert_stocks([{"stock_id": sid, "name": sid, "market": market}
                        for sid, market in [("2330", "twse"), ("6488", "tpex"), ("2317", "twse")]])
    conn.execute("INSERT INTO watchlist(stock_id) VALUES ('2330'),('6488')")
    # 加權指數尚未同步至 12/31，12/30 不能誤計為需要回補的另一週。
    dates = [PREVIOUS, date(2026, 12, 23), HOLIDAY_WEEK, date(2026, 12, 30)]
    repo.upsert("market_series", [{"series": "taiex", "date": d, "value": 20_000} for d in dates])
    repo.upsert("daily_prices", [{"stock_id": sid, "date": d, "close": 90}
                                 for d in dates for sid in ["2330", "6488", "2317"]])
    repo.upsert_chips([{"stock_id": "6488", "date": HOLIDAY_WEEK, "major_holder_pct": 18},
                       {"stock_id": "2330", "date": HOLIDAY_WEEK, "trust_net": 42}])
    exchange = ExchangeClient(load_settings("free"), Reports())
    exchange.settings.sources["tdcc"]["weeks_per_run"] = 1
    return repo, exchange


def test_weekly_limited_history_then_full_and_idempotent(history):
    repo, exchange = history
    assert update_holders(repo, exchange, LATEST) == {
        "rows": 2, "date": "2026-12-31", "history_rows": 1, "pending_weeks": 1, "warnings": []}
    assert exchange.http.lookups == [LATEST, HOLIDAY_WEEK]
    assert repo.conn.execute("SELECT major_holder_pct,trust_net FROM chips WHERE stock_id='2330' AND date=%s",
                             (HOLIDAY_WEEK,)).fetchone() == (51, 42)
    assert update_holders(repo, exchange, LATEST, history=True)["history_rows"] == 2
    assert exchange.http.lookups == [LATEST, HOLIDAY_WEEK, LATEST, PREVIOUS]
    result = update_holders(repo, exchange, LATEST, history=True)
    assert result["history_rows"] == result["pending_weeks"] == 0
    assert len(exchange.http.lookups) == 4
    assert repo.conn.execute("SELECT count(*) FROM chips WHERE major_holder_pct IS NOT NULL").fetchone()[0] == 6


def test_weekly_only_fills_trading_dates_after_listing(history):
    repo, exchange = history
    repo.conn.execute("UPDATE stocks SET listed_date='2026-12-21' WHERE stock_id='2330'")
    repo.conn.execute("UPDATE daily_prices SET close=NULL WHERE stock_id='6488' AND date=%s", (PREVIOUS,))
    result = update_holders(repo, exchange, LATEST, history=True)
    assert result["history_rows"] == 1 and result["pending_weeks"] == 0
    assert exchange.http.lookups == [LATEST, HOLIDAY_WEEK]


def test_history_rejects_divergence_preserves_official_and_previous(history):
    repo, exchange = history
    exchange.http.files[LATEST] = _report(LATEST, 40)
    result = update_holders(repo, exchange, LATEST, history=True)
    assert result["warnings"] and result["history_rows"] == 0 and result["pending_weeks"] == 2
    assert exchange.http.lookups == [LATEST]
    assert repo.conn.execute("SELECT major_holder_pct FROM chips WHERE stock_id='2330' AND date=%s",
                             (LATEST,)).fetchone()[0] == 50
    exchange.http.files[LATEST] = _report(LATEST)
    repo.conn.execute("UPDATE chips SET major_holder_pct=20 WHERE stock_id='6488' AND date=%s", (HOLIDAY_WEEK,))
    result = update_holders(repo, exchange, LATEST, history=True)
    assert result["warnings"] and result["history_rows"] == 2 and result["pending_weeks"] == 1
    assert repo.conn.execute("SELECT major_holder_pct FROM chips WHERE stock_id='6488' AND date=%s",
                             (HOLIDAY_WEEK,)).fetchone()[0] == 20
    assert repo.conn.execute("SELECT major_holder_pct FROM chips WHERE stock_id='2330' AND date=%s",
                             (HOLIDAY_WEEK,)).fetchone()[0] is None


def test_future_distribution_cannot_be_saved(history):
    repo, exchange = history
    with pytest.raises(SourceError, match="未來"):
        update_holders(repo, exchange, HOLIDAY_WEEK)
    assert not exchange.http.lookups
    assert not repo.conn.execute("SELECT 1 FROM chips WHERE date=%s", (LATEST,)).fetchone()


@pytest.mark.parametrize(("old", "new"), [
    ("持股分級", "其他"), ("20261231", "20261224"), (",15,", ",14,"), (",15,", ",16,"),
    (",15,", ",18,"), (",1,43", ",1,NaN"), (",1,43", ",1,-1"), (",1,43", ",1,98"), (",1,100", ",1,99"),
])
def test_corrupt_distribution_rejected(old, new):
    with pytest.raises(SourceError):
        parse_distribution(_report(LATEST).replace(old, new, 1), 12, expected=LATEST)


def test_holdings_used_on_next_session_only():
    idx = pd.bdate_range("2026-01-01", periods=40)
    prices = pd.DataFrame({"close": 100.0, "volume": 1_000_000.0}, index=idx)
    ch = pd.DataFrame({"foreign_net": 0.0, "trust_net": 0.0, "dealer_net": 0.0, "foreign_holding_pct": 50.0,
                       "margin_balance": 1000.0, "short_balance": 10.0, "major_holder_pct": np.nan,
                       "branches": None}, index=idx)
    ch.loc[idx[[0, 5, 10, 15, 20]], "major_holder_pct"] = [50, 51, 52, 53, 54]
    indicator = chips(ch, prices, load_settings("free").scoring)["major_holders"]
    assert indicator.current(idx[20].date()) is None
    assert indicator.series.iloc[21] == 4
    assert np.isnan(indicator.series.iloc[32])


def test_pledges_missing_not_zero_and_old_report_does_not_replace_new(history):
    repo, _ = history
    assert repo.set_pledge_ratios({"2330": 22, "6488": 8}, HOLIDAY_WEEK) == 2
    assert repo.set_pledge_ratios({"2330": 0}, LATEST) == 1
    assert repo.set_pledge_ratios({"2330": 12}, PREVIOUS) == 0
    assert repo.set_pledge_ratios({}, LATEST) == 0
    assert repo.conn.execute("SELECT stock_id,pledge_ratio,pledge_date FROM stocks ORDER BY stock_id").fetchall() == [
        ("2317", None, None), ("2330", 0, LATEST), ("6488", 8, HOLIDAY_WEEK)]


@pytest.mark.parametrize("otc", [
    [], [{"Date": "1150818", "CompanyName": "6488 環球晶 0"}], [{"CompanyName": "6488 環球晶 0"}],
    [{"Date": "1150819", "CompanyName": "6488 環球晶 120"}], [{"Date": "1150819", "CompanyName": "6488 環球晶 --"}],
    [{"Date": "1150819", "CompanyName": "2330 台積電 0"}],
])
def test_malformed_pledge_reports_fail_closed(otc, monkeypatch):
    ex = ExchangeClient(load_settings("free"), Reports())
    listed = [{"出表日期": "1150819", "公司名稱": "2330 台積電 0.00"}]
    monkeypatch.setattr(ex, "raw", lambda market, key: listed if market == "twse" else otc)
    with pytest.raises(SourceError):
        ex.pledge_ratios()


def test_pledge_csv_fallback_matches_openapi_and_respects_multiline_rows(monkeypatch):
    ex = ExchangeClient(load_settings("free"), Reports())
    urls = []

    def primary(market, key):
        if market == "tpex":
            return [{"Date": "1150819", "CompanyName": "6488 環球晶 3.62"}]
        raise SourceError("連線失敗")

    def read(url):
        urls.append(url)
        return '\ufeff出表日期,百分比,公司名稱\r\n1150819,10 以下,"2330 台積電 0\r\n2317 鴻海 5.01\r\n"\r\n'.encode()

    monkeypatch.setattr(ex, "raw", primary)
    monkeypatch.setattr(ex.http, "get_bytes", read)
    assert ex.pledge_ratios() == ({"2330": 0, "2317": 5.01, "6488": 3.62}, date(2026, 8, 19))
    assert urls == ["https://mopsfin.twse.com.tw/opendata/t187ap09_L.csv"]


@pytest.mark.parametrize("body", [
    "<html>稍後再試</html>",
    '出表日期,百分比,公司名稱\n1150819,10 以下,"2330 台積電 1',
    "出表日期,百分比,公司名稱\n1150819,10 以下,2330 台積電 1,多欄",
    "出表日期,百分比,公司名稱\n1150818,10 以下,6488 環球晶 1",
])
def test_bad_pledge_csv_or_wrong_date_does_not_update_holdings(body, monkeypatch):
    ex = ExchangeClient(load_settings("free"), Reports())

    def primary(market, key):
        if market == "twse":
            return [{"出表日期": "1150819", "公司名稱": "2330 台積電 1"}]
        raise SourceError("timeout")

    monkeypatch.setattr(ex, "raw", primary)
    monkeypatch.setattr(ex.http, "get_bytes", lambda url: body.encode())
    with pytest.raises(SourceError):
        ex.pledge_ratios()
