"""每週持股使用公開檔的資料日期，不能把無交易的結算日提前到上一個交易日。"""

import hashlib
from datetime import date

import pandas as pd
import pytest

from engine.config import load_settings
from engine.holder_history import _missing_weeks, update_holders
from engine.repository import Repository
from engine.scoring.indicators import _released_holdings
from engine.sources.common import SourceError
from engine.sources.exchanges import ExchangeClient
from engine.sources.tdcc import _share_counts, archive_distribution
from engine.tests.test_holder_history import LATEST, _report

DAY = date(2026, 2, 13)
LAST = date(2026, 2, 11)
FIELDS = ["code", "tp", "ts", "adj"] + [f"{k}{i}" for k in "ps" for i in range(1, 16)]
# 股數合計包含一筆負調整。逐級截位後加總，不能先合併股數才截位。
ROW = ["2330", 4, 6_000_000, -100_000, *([0] * 11), 1, 1, 1, 1, *([0] * 11), 500_000, 700_000, 900_000, 4_000_000]


def csv_file(row=ROW):
    return (",".join(FIELDS) + "\n" + ",".join(map(str, row)) + "\n").encode()


def test_week_includes_all_amounts_and_keeps_negative_adjustment_separate():
    body = csv_file()
    # 此試件第 12 至 15 級合計超過 100%，即使總股數含調整也不能採用。
    with pytest.raises(SourceError, match="比例異常"):
        _share_counts(body, 12, DAY)
    row = ROW.copy()
    row[1] = 5
    row[2] = 7_000_000
    row[4] = 1
    row[19] = 1_000_000
    assert _share_counts(csv_file(row), 12, DAY) == [
        {"stock_id": "2330", "date": DAY, "major_holder_pct": 7.14 + 10 + 12.85 + 57.14}]


@pytest.mark.parametrize(("i", "bad"), [(0, "0000"), (1, 500), (2, -1), (3, 0), (4, -1), (19, "x")])
def test_inconsistent_counts_are_not_silently_used(i, bad):
    row = ROW.copy()
    row[i] = bad
    with pytest.raises(SourceError):
        _share_counts(csv_file(row), 12, DAY)


def test_week_file_digest_and_original_report_date():
    class Example:
        def get_bytes(self, url):
            assert url.endswith("data/20260417.csv")
            return _report(date(2026, 4, 18)).encode()

    exchange = ExchangeClient(load_settings("free"), Example())
    stamp = date(2026, 4, 17)
    with pytest.raises(SourceError, match="版本"):
        archive_distribution(exchange, stamp)
    rule = exchange.settings.sources["tdcc"]["early_files"][stamp.isoformat()]
    rule["sha256"] = hashlib.sha256(_report(date(2026, 4, 18)).encode()).hexdigest()
    with pytest.raises(SourceError, match="日期"):
        archive_distribution(exchange, stamp)


def test_untraded_friday_is_not_assigned_to_previous_close():
    dates = pd.DatetimeIndex(["2026-02-10", "2026-02-11", "2026-02-23", "2026-02-24"])
    reported = pd.Series([40, 41, 42], index=pd.DatetimeIndex(["2026-02-10", "2026-02-13", "2026-02-23"]))
    actual = _released_holdings(reported, dates)
    assert pd.isna(actual.iloc[0])
    assert actual.iloc[1:].tolist() == [40, 41, 42]
    stale = _released_holdings(reported.iloc[:1], pd.DatetimeIndex(["2026-02-10", "2026-05-29"]))
    assert stale.isna().all()


def test_missing_week_is_indexed_by_actual_report_date(conn):
    repo = Repository(conn)
    repo.upsert_stocks([{"stock_id": "2330", "market": "twse", "name": "範例"}])
    conn.execute("INSERT INTO watchlist(stock_id) VALUES ('2330')")
    repo.upsert("market_series", [{"series": "taiex", "date": LAST, "value": 22_000}])
    repo.upsert("daily_prices", [{"stock_id": "2330", "date": LAST, "close": 150}])
    gaps, _ = _missing_weeks(repo, date(2026, 2, 1), LATEST, [DAY])
    assert dict(gaps) == {DAY: {"2330"}}

    class Files:
        def get_text(self, url):
            return _report(LATEST)

        def get_bytes(self, url):
            if url.endswith("/2026-12-31.csv"):
                return _report(LATEST).encode()
            assert url.endswith("/2026-02-13.csv")
            return raw

    row = ROW.copy()
    row[1] = 5
    row[2] = 7_000_000
    row[4] = 1
    row[19] = 1_000_000
    raw = csv_file(row)
    exchange = ExchangeClient(load_settings("free"), Files())
    exchange.settings.sources["tdcc"]["early_files"][DAY.isoformat()]["sha256"] = hashlib.sha256(raw).hexdigest()
    assert update_holders(repo, exchange, LATEST)["history_rows"] == 0
    assert update_holders(repo, exchange, LATEST, history=True)["history_rows"] == 1
    assert not _missing_weeks(repo, date(2026, 2, 1), LATEST, [DAY])[0]
    assert conn.execute("SELECT date FROM chips WHERE date < %s", (LATEST,)).fetchall() == [(DAY,)]
