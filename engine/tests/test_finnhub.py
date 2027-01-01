from datetime import datetime, timedelta

import httpx
import pytest

from engine.config import TZ, load_settings
from engine.portfolio.monitor import check_holding
from engine.repository import Repository
from engine.scoring.finnhub import apply_events, evaluate, fetch_sources, score_events
from engine.scoring.model import ScoreResult

NOW = datetime(2026, 11, 6, 20, tzinfo=TZ)
DAY = NOW.date()
SETTINGS = load_settings("free")
CFG = SETTINGS.scoring["finnhub"]


def story(title, hours=0):
    return {"headline": title, "datetime": int((NOW - timedelta(hours=hours)).timestamp()),
            "url": "https://example.org/news"}


def earnings(actual, estimate=1, offset=0, symbol="TSM"):
    return {"date": (DAY + timedelta(days=offset)).isoformat(), "symbol": symbol, "epsActual": actual,
            "epsEstimate": estimate, "hour": "bmo"}


def calculate(data, sid="2330", base=70, horizon="short"):
    result = ScoreResult(sid, DAY, horizon, total=base)
    impacts = evaluate(CFG, data, {sid}, NOW)
    apply_events(result, impacts.get(sid, []), CFG, NOW.isoformat())
    return result


def test_dedup_scope_and_caps():
    s = story("TSMC raises revenue guidance")
    data = {"市場": [s], "TSM": [s, story("TSMC raises outlook")], "財報": [earnings(1.2)]}
    assert calculate(data).total == 72.5
    assert calculate(data, "3131").total == 71.25
    assert calculate(data, "2603").total == 70
    assert calculate(data, horizon="long").total == 71.5
    data["市場"].append(story("Nvidia wins major contract"))
    r = calculate(data)
    assert r.total == 72.5 and len(r.breakdown["finnhub"]["events"]) == 3
    assert calculate(data, base=99).total == 100
    assert calculate(data, base=None).total is None


def test_no_speculation_cross_company_or_future():
    data = {"市場": [story("Nvidia cuts guidance?", 0), story("Nvidia supplier cuts forecast"),
                   story("TSMC raises outlook", -1), story("TSMC lowers guidance", 73),
                   story("TSMC cuts forecast as Nvidia slashes outlook"), story("TSMC denies it cuts guidance")]}
    assert calculate(data).total == 70
    assert calculate({"市場": [story("TSMC cuts forecast"), story("TSMC raises forecast")]}).total == 70
    assert calculate({"財報": [earnings(-9, offset=2)]}).total == 70
    assert calculate({"財報": [earnings(-9, offset=1)]}).total == 69.5
    assert calculate({"財報": [earnings(-9, offset=-3)]}).total == 70


@pytest.mark.parametrize(("actual", "estimate", "expected"), [(0, 1, 68.5), (-0.9, -1, 71.5), (1, 0, 70),
                                                              (1.01, 1, 70), (1, None, 70), ("壞資料", 1, 70)])
def test_earnings_uses_actual_and_valid_estimate(actual, estimate, expected):
    assert calculate({"財報": [earnings(actual, estimate)]}).total == expected


def test_sell_requires_corroboration_and_pending_does_not_force_sale():
    def check(result, close=99):
        h = {"stock_id": result.stock_id, "opened_date": DAY, "avg_cost": 100}
        scores = {"short": {"total": result.total, "date": DAY.isoformat(), **result.breakdown}}
        return check_holding(h, [(DAY, close)], scores, [], DAY, False, SETTINGS.risk, CFG)["triggered"]

    pending = calculate({"財報": [earnings(None)]}, base=45)
    assert pending.total == 44.5 and pending.breakdown["finnhub"]["block"]
    assert not check(pending)
    assert "score_drop" in check(calculate({"財報": [earnings(0.8)]}, base=46))
    data = {"財報": [earnings(0.8)], "市場": [story("TSMC cuts forecast")]}
    assert "finnhub" in check(calculate(data))
    assert not check(calculate(data), close=101)
    assert not check(calculate(data, "3131"))
    assert not check(calculate({"市場": [story("TSMC cuts forecast")]}))


def test_replay_and_api_outage(conn, monkeypatch):
    repo = Repository(conn)
    repo.upsert_stocks([{"stock_id": "2330", "name": "台積電", "market": "twse", "industry": "半導體業"}])
    monkeypatch.setenv("FINNHUB_API_KEY", "test")
    monkeypatch.setattr("engine.scoring.finnhub.fetch_sources",
                        lambda *_: ({"財報": [earnings(.85)], "市場": [story("TSMC cuts forecast")]}, []))
    r = ScoreResult("2330", DAY, "short", total=60)
    score_events(repo, [r], CFG, DAY, NOW)
    assert r.total == 57.5
    repo.upsert("scores", [r.row()])
    assert repo.latest_scores("2330", DAY)["short"]["finnhub"]["delta"] == -2.5
    monkeypatch.setattr("engine.scoring.finnhub.fetch_sources", lambda *_: ({}, ["金鑰失效"]))
    score_events(repo, [r], CFG, DAY, NOW)
    assert r.total == 57.5
    monkeypatch.setattr("engine.scoring.finnhub.fetch_sources", lambda *_: pytest.fail("歷史重跑不可呼叫即時資料"))
    r = ScoreResult("2330", DAY, "short", total=61)
    score_events(repo, [r], CFG, DAY, NOW + timedelta(days=10))
    assert r.total == 58.5


def test_rate_limit_and_headers(monkeypatch):
    def send(self, req, **kwargs):
        assert req.headers["X-Finnhub-Token"] == "private" and "private" not in str(req.url)
        return httpx.Response(429, request=req)

    monkeypatch.setattr(httpx.Client, "send", send)
    assert fetch_sources(CFG, ["TSM"], NOW, "private") == ({}, ["查詢達上限"])
