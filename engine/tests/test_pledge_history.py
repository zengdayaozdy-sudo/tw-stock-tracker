"""董監質押月報使用交易所分別標示的出表日。"""

from datetime import date

import pytest

from engine.backtest.plan import CachedIndicators
from engine.config import load_settings
from engine.pledge_history import fill, previous, save_month
from engine.repository import Repository
from engine.scoring.loader import load_frames
from engine.scoring.model import score_universe
from engine.sources.common import SourceError
from engine.sources.exchanges import ExchangeClient
from engine.sources.pledges import parse_pledge_month
from engine.tests.test_scoring import AS_OF, frames

NOV = date(2026, 11, 1)
LISTED = date(2026, 12, 21)
OTC = date(2026, 12, 18)
HTML = """<html><body><pre>[IRB180] 董 事 、 監 察 人 質 權 設 定 日 期 :115/12/21
佔 董 事 及 監 察 人 實 際 持 有 股 數 彙 總 表
<script>document.write('<input type=hidden name=Market value="sii">');</script>
資 料 年 月 : 11511</pre>
<table>
<tr><td NOWRAP>百 分 比</td><td>公 司 名 稱</td></tr>
<tr><td>90 以上</td><td>1111 測試甲 90.02</td></tr>
<tr><td>20 以上</td><td>2222 測 試 乙 22.30</td></tr>
<tr><td>20 以下</td><td>3333 測試丙 0.00</td><td> </td></tr>
</table></body></html>"""


def test_month_data_html_and_zero():
    assert parse_pledge_month(HTML.encode("cp950"), "twse", NOV) == (
        {"1111": 90.02, "2222": 22.30, "3333": 0.0}, LISTED)
    assert previous(date(2027, 1, 14)) == date(2026, 12, 1)


@pytest.mark.parametrize("before,after", [
    ("sii", "otc"), ("11511", "11510"), ("IRB180", "IRB190"), ("115/12/21", "115/12/33"),
    ("115/12/21", "115/11/21"), ("3333", "2222"), ("90.02", "89.00"), ("90.02", "120.00"),
    ("22.30", "--"), ("0.00", "-1.00"), ("百 分 比", "金額"), ("20 以下", "20 以上"),
    ("</html>", ""), ("2222", "2222A"), ("0.00", "0"), ("<td>1111", "<td><td>1111"),
])
def test_reject_incomplete_malformed_and_unrelated_month(before, after):
    with pytest.raises(SourceError):
        parse_pledge_month(HTML.replace(before, after).encode("cp950"), "twse", NOV)


def test_request_uses_official_roc_year_and_padded_month():
    urls = []

    class Fake:
        def get_bytes(self, url):
            urls.append(url)
            return HTML.replace("sii", "otc").replace("11511", "11507").encode("cp950")

    exchange = ExchangeClient(load_settings("free"), Fake())
    with pytest.raises(SourceError, match="公司數不足"):
        exchange.pledge_month("tpex", date(2026, 7, 1))
    assert urls == ["https://siis.twse.com.tw/publish/otc/115IRB180_07.HTM"]


def two_markets(conn):
    repo = Repository(conn)
    repo.upsert_stocks([{"stock_id": k, "market": m, "name": k} for k, m in (
        ("2330", "twse"), ("6488", "tpex"))])
    return repo


def test_archive_replay_and_latest_snapshot(conn):
    repo = two_markets(conn)
    assert save_month(repo, "twse", NOV, LISTED, {"2330": 0.0, "9999": 52.0}) == (1, 1)
    assert save_month(repo, "twse", NOV, LISTED, {"2330": 8.7}) == (0, 0)
    assert save_month(repo, "twse", previous(NOV), date(2026, 11, 19), {"2330": 77.25}) == (1, 0)
    assert repo.set_pledge_ratios({"2330": 50}, LISTED) == 0
    assert conn.execute("SELECT pledge_ratio,pledge_date FROM stocks WHERE stock_id='2330'").fetchone() == (0, LISTED)
    during = load_frames(repo, ["2330"], OTC, 3)["2330"]
    assert during.pledge is None
    assert during.pledge_history == ((date(2026, 11, 19), 77.25),)
    after = load_frames(repo, ["2330"], LISTED, 3)["2330"]
    assert after.pledge_history[-1] == (LISTED, 0.0)
    assert len(after.pledge_history) == 2


def test_company_transferred_during_period_keeps_both_publication_dates(conn):
    repo = two_markets(conn)
    assert save_month(repo, "twse", NOV, LISTED, {"2330": 12.34}) == (1, 1)
    assert save_month(repo, "tpex", NOV, OTC, {"2330": 12.34}) == (1, 0)
    assert load_frames(repo, ["2330"], OTC, 2)["2330"].pledge_history == ((OTC, 12.34),)
    assert load_frames(repo, ["2330"], LISTED, 2)["2330"].pledge_history == ((OTC, 12.34), (LISTED, 12.34))


def test_independent_report_dates_and_backfill_filter(conn):
    repo = two_markets(conn)

    class Source:
        def pledge_month(self, market, month):
            if month == NOV:
                return ({"2330": 7.25}, LISTED) if market == "twse" else ({"6488": 0}, OTC)
            return ({"2330": 6}, date(2026, 11, 20)) if market == "twse" else ({"6488": 1}, date(2026, 11, 18))

    warnings = []
    assert fill(repo, Source(), OTC, warnings)["pledge_history"] == 3
    assert conn.execute("SELECT pledge_date FROM stocks ORDER BY stock_id").fetchall() == [(date(2026, 11, 20),), (OTC,)]
    assert fill(repo, Source(), LISTED, warnings, start=LISTED, ids=["6488"])["pledge_history"] == 0
    assert fill(repo, Source(), LISTED, warnings)["pledge_history"] == 1
    assert fill(repo, Source(), LISTED, warnings)["pledge_history"] == 0
    assert not warnings


def test_wait_for_publication_and_stop_at_rate_limit(conn):
    repo = two_markets(conn)

    class Source:
        def pledge_month(self, market, month):
            if month == NOV:
                raise SourceError("HTTP 404")
            raise SourceError("HTTP 429")

    warnings = []
    counts = fill(repo, Source(), OTC, warnings)
    assert counts["pledge_requests"] == 3
    assert len(warnings) == 1 and "429" in warnings[0]
    assert conn.execute("SELECT count(*) FROM pledge_history").fetchone() == (0,)


def test_pledge_score_and_notes_do_not_leak_later_report():
    s = load_settings("free")
    stock = frames("2330", .001)
    first = date(2026, 10, 19)
    second = date(2026, 11, 19)
    stock.pledge_history = ((first, 37.0), (second, 84.5))
    stock.pledge = (date(2026, 12, 21), 71.0)
    stocks = {stock.stock_id: stock}
    cache = CachedIndicators(stocks, s.scoring)
    ind = cache(stock, AS_OF, s.scoring)["pledge"]
    assert ind.current(date(2026, 10, 18)) is None
    assert ind.current(second) == 0.0
    assert ind.current(first) == pytest.approx(.43)
    assert ind.current(AS_OF) == pytest.approx(.43)
    assert ind.current(LISTED) == pytest.approx(.09)
    assert ind.current(date(2027, 4, 1), s.scoring["max_stale_days"][ind.freq]) is None
    detailed = score_universe(s, stocks, {}, AS_OF, cache)
    plain = score_universe(s, stocks, {}, AS_OF, cache, explain=False)
    assert [x.total for x in detailed] == [x.total for x in plain]
    rows = [i for x in detailed for i in x.breakdown["indicators"] if i["key"] == "pledge"]
    assert rows and all("質押 37.0%（2026-10-19 出表）" in r["note"] for r in rows)
