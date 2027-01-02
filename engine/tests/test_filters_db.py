"""濾網與資料庫整合測試：用假的資料來源跑完流動性、排雷、燈號、族群、事件，並驗證可重跑。"""

from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd
import pytest

from engine.ai import FallbackJudge, RuleJudge
from engine.config import TZ, load_settings
from engine.filters.runner import run_filters, run_liquidity, run_news, screen_summary
from engine.repository import Repository

AS_OF = date(2026, 11, 6)
DATES = pd.bdate_range(end=pd.Timestamp(AS_OF), periods=90)
STOCKS = {
    # 代號: (產業, 每日漲幅, 每日成交股數)
    "2330": ("半導體業", 0.004, 30_000_000),
    "2303": ("半導體業", 0.003, 20_000_000),
    "1101": ("水泥工業", -0.004, 5_000_000),
    "1102": ("水泥工業", -0.003, 4_000_000),
    "2603": ("航運業", 0.0, 8_000_000),
    "9999": ("其他", 0.001, 100_000),  # 流動性不足
}


@pytest.fixture()
def repo(conn):
    r = Repository(conn)
    r.upsert_stocks([{"stock_id": s, "name": s, "market": "twse", "industry": ind} for s, (ind, _, _) in STOCKS.items()])
    rows = []
    for sid, (_ind, drift, vol) in STOCKS.items():
        closes = 100 * np.cumprod(np.full(len(DATES), 1 + drift))
        rows += [{"stock_id": sid, "date": d.date(), "open": c, "high": c, "low": c, "close": float(c),
                  "volume": vol, "turnover": None} for d, c in zip(DATES, closes, strict=True)]
    r.upsert("daily_prices", rows)
    with conn.cursor() as cur:
        cur.executemany("INSERT INTO watchlist (stock_id) VALUES (%s)", [(s,) for s in STOCKS])
        cur.execute("UPDATE stocks SET status = '{attention}' WHERE stock_id = '2603'")
        for ind in {v[0] for v in STOCKS.values()}:
            cur.execute("INSERT INTO groups (name, kind) VALUES (%s, 'industry') RETURNING group_id", (ind,))
            gid = cur.fetchone()[0]
            cur.executemany("INSERT INTO group_members VALUES (%s, %s)",
                            [(gid, s) for s, v in STOCKS.items() if v[0] == ind])
    r.upsert("scores", [
        {"stock_id": s, "date": AS_OF, "horizon": h, "total": t, "fundamental": t, "technical": t, "chips": t,
         "breakdown": {}, "status": "ok"}
        for s, t in {"2330": 80, "2303": 70, "1101": 30, "1102": 35, "2603": 50, "9999": 55}.items()
        for h in ("short", "long")
    ])
    # 已公布 10 月營收的只有 2330
    r.upsert("financials", [{"stock_id": "2330", "period_type": "month", "period": "2026-10",
                             "published_date": date(2026, 11, 5), "metrics": {"revenue": 1}}])
    conn.commit()
    return r


class FakeExchange:
    http = None
    last_errors: list = []

    def __init__(self, taiex_drift=0.002):
        self.taiex_drift = taiex_drift
        self.amount_days: list[date] = []

    def market_turnover_month(self, month):
        return [{"series": "twse_turnover", "date": AS_OF, "value": 1.0e12}] if month <= AS_OF else []

    def institutional_amount(self, d):
        self.amount_days.append(d)
        return [{"series": k, "date": d, "value": v} for k, v in
                (("inst_foreign", -6.8e8), ("inst_trust", 1.2e10), ("inst_dealer", -6.5e9))]

    def announcements(self):
        t = datetime(2026, 11, 6, 17, 30, tzinfo=TZ)
        return [
            {"stock_id": "1101", "published_at": t, "source": "twse_announcement",
             "title": "公告本公司董事會決議辦理現金增資", "body": "發行新股", "url": None},
            {"stock_id": "2330", "published_at": t, "source": "twse_announcement",
             "title": "公告本公司董事會通過第三季財報", "body": None, "url": None},
            {"stock_id": "8888", "published_at": t, "source": "twse_announcement",  # 不在自選股
             "title": "現金增資", "body": None, "url": None},
        ]

    def taiex_month(self, month):
        out = []
        for i, d in enumerate(DATES):
            if d.month == month.month and d.year == month.year:
                out.append({"series": "taiex", "date": d.date(), "value": 20000 * (1 + self.taiex_drift) ** i})
        return out

    def conferences(self, market, month):
        return []

    def ex_dividend_events(self):
        return [{"stock_id": "2303", "date": date(2026, 11, 10), "event_type": "除權息", "note": "除息"},
                {"stock_id": "8888", "date": date(2026, 11, 10), "event_type": "除權息", "note": "除息"}]

    def shareholder_meetings(self):
        return [{"stock_id": "2330", "date": date(2026, 6, 1), "event_type": "股東會", "note": "股東常會"}]

    def holidays(self):
        return set()


@pytest.fixture(autouse=True)
def fake_markets(monkeypatch):
    calls = []

    def read(repo, exchange, series, start, end, warnings):
        calls.append(series)
        bearish = exchange.taiex_drift < 0 or isinstance(exchange, VShapeExchange)
        sign = -1 if bearish else 1
        rows = []
        for i, day in enumerate(pd.bdate_range(end=pd.Timestamp(AS_OF), periods=60)):
            value = {"sox": 9000 * (1 + sign * 0.003) ** i, "tsm_adr": 180 * (1 + sign * 0.003) ** i,
                     "usd_twd": 32.05 * (1 - sign * 0.001) ** i, "foreign_tx_oi": -60000 if bearish else 5000,
                     "etf_0050": 90 + i * 0.1}[series]
            rows.append({"series": series, "date": day.date(), "value": value})
        return rows

    monkeypatch.setattr("engine.filters.runner.missing_points", read)
    return calls


def test_liquidity_step(repo):
    settings = load_settings("free")
    result = run_liquidity(settings, repo, AS_OF)
    reasons = {(f["stock_id"], f["reason"]) for f in result["flags"]}
    assert ("2603", "注意股") in reasons
    assert any(s == "9999" and "日均量" in r for s, r in reasons)
    assert result["excluded"] == 2
    # 重跑不會重複
    run_liquidity(settings, repo, AS_OF)
    assert len(repo.flags(AS_OF)["9999"]) == 1


def test_news_step_with_rule_fallback(repo):
    settings = load_settings("free")
    judge = FallbackJudge(None, RuleJudge(settings.filters["news"]))
    result = run_news(settings, repo, FakeExchange(), None, judge, AS_OF)
    assert result["collected"] == 2 and result["judged"] == 2
    assert [f["stock_id"] for f in result["flags"]] == ["1101"]
    # 重跑：同一則不重複收集、不重複判讀
    again = run_news(settings, repo, FakeExchange(), None, judge, AS_OF)
    assert again["judged"] == 0 and again["excluded"] == 1
    with repo.conn.cursor() as cur:
        cur.execute("SELECT count(*), count(*) FILTER (WHERE judged_by = 'rules') FROM news")
        assert cur.fetchone() == (2, 2)
    # 三天後超出 lookback 期間，不再排除
    later = run_news(settings, repo, FakeExchange(), None, judge, AS_OF + timedelta(days=5), collect=False)
    assert later["excluded"] == 0


def test_filters_step_bullish(repo):
    settings = load_settings("free")
    run_liquidity(settings, repo, AS_OF)
    ex = FakeExchange()
    result = run_filters(settings, repo, ex, AS_OF)
    assert result["warnings"] == []
    assert result["light"] == "bullish"
    # 盤勢總結用的集中市場成交金額與三大法人金額：逐日補缺，再跑一次不重抓
    assert repo.series("twse_turnover", AS_OF, AS_OF) == [(AS_OF, 1.0e12)]
    assert AS_OF in ex.amount_days and repo.series("inst_foreign", AS_OF, AS_OF) == [(AS_OF, -6.8e8)]
    ex2 = FakeExchange()
    run_filters(settings, repo, ex2, AS_OF)
    assert ex2.amount_days == []
    assert result["weak_groups"] == ["航運業", "水泥工業"]  # 4 個族群 × 30% → 後 2 名

    with repo.conn.cursor() as cur:
        cur.execute("SELECT light, inputs, group_strength FROM market WHERE date = %s", (AS_OF,))
        light, inputs, strength = cur.fetchone()
    assert light == "bullish" and inputs["total"] == result["light_total"]
    assert not inputs["tsmc_adr_premium"].get("missing")
    assert strength[0]["name"] == "半導體業"

    summary = screen_summary(repo, AS_OF)
    assert summary["1101"]["block"] == ["弱勢族群：水泥工業"]
    assert summary["2603"]["block"] == ["弱勢族群：航運業"]
    assert "2330" not in summary or not summary["2330"]["block"]
    assert any("除權息 11/10" in w for w in summary["2303"]["warn"])
    assert any("月營收" in w for w in summary["2303"]["warn"])          # 尚未公布 10 月營收
    assert not any("月營收" in w for w in summary.get("2330", {}).get("warn", []))

    # 被排除的股票在 scores 標記 excluded
    with repo.conn.cursor() as cur:
        cur.execute("SELECT stock_id FROM scores WHERE date = %s AND status = 'excluded' AND horizon = 'short' "
                    "ORDER BY 1", (AS_OF,))
        assert [r[0] for r in cur.fetchall()] == ["2603", "9999"]


def test_filters_step_bearish_blocks_all_and_rerun_is_stable(repo):
    settings = load_settings("free")
    result = run_filters(settings, repo, FakeExchange(taiex_drift=-0.004), AS_OF)
    assert result["light"] == "bearish"
    summary = screen_summary(repo, AS_OF)
    assert all("大盤燈號偏空" in summary[s]["block"] for s in STOCKS)

    # 改成偏多後重跑（只用資料庫既有資料），偏空擋買進的旗標要清掉
    with repo.conn.cursor() as cur:
        cur.execute("DELETE FROM market_series")
    repo.conn.commit()
    run_filters(settings, repo, FakeExchange(), AS_OF)
    summary = screen_summary(repo, AS_OF)
    assert not any("大盤燈號偏空" in summary.get(s, {}).get("block", []) for s in STOCKS)


def test_institutional_amount_reviews_prior_dates_and_repairs_any_partial_series(repo):
    settings = load_settings("free")
    run_filters(settings, repo, FakeExchange(), AS_OF)
    first = DATES[-10].date()
    prev = DATES[-2].date()
    prev2 = DATES[-3].date()
    # 只有最新一天的投信與較早一天的自營商缺值，外資都有。前日投信仍為早報金額。
    repo.conn.execute("DELETE FROM market_series WHERE (series='inst_trust' AND date=%s) "
                      "OR (series='inst_dealer' AND date=%s)", (AS_OF, first))
    repo.conn.execute("UPDATE market_series SET value=1 WHERE series='inst_trust' AND date=%s", (prev,))
    repo.conn.commit()
    ex = FakeExchange()
    run_filters(settings, repo, ex, AS_OF)
    assert ex.amount_days == [AS_OF, prev, prev2, first]
    assert repo.series("inst_trust", prev, AS_OF) == [(prev, 1.2e10), (AS_OF, 1.2e10)]
    assert repo.series("inst_dealer", first, first) == [(first, -6.5e9)]
    ex.amount_days.clear()
    run_filters(settings, repo, ex, AS_OF)
    assert not ex.amount_days


def test_market_series_incremental_refresh(repo, fake_markets):
    settings = load_settings("free")
    run_filters(settings, repo, FakeExchange(), AS_OF)
    n = repo.series("taiex", AS_OF - timedelta(days=400), AS_OF)
    assert len(n) == len(DATES) - sum(1 for d in DATES if d.date() < AS_OF - timedelta(days=200))
    assert set(fake_markets) == {"sox", "tsm_adr", "usd_twd", "foreign_tx_oi", "etf_0050"}


def test_filters_step_sponsor_plan_uses_market_wide_groups(repo):
    settings = load_settings("sponsor")
    with repo.conn.cursor() as cur:
        cur.execute("DELETE FROM watchlist")  # 付費模式不看自選股
    repo.conn.commit()
    result = run_filters(settings, repo, FakeExchange(), AS_OF)
    assert result["groups_ranked"] == 4
    assert "1101" in screen_summary(repo, AS_OF)


class MopsExchange(FakeExchange):
    def __init__(self):
        super().__init__()
        self.days = []
        self.details = 0

    def mops_announcements(self, day):
        self.days.append(day)
        t = datetime(day.year, day.month, day.day, 16, 0, tzinfo=TZ)
        return [{"stock_id": "1101", "published_at": t, "source": "mops", "title": f"董事會決議現金增資 {day}",
                 "body": None, "url": None, "detail_params": {"companyId": "1101"}},
                {"stock_id": "8888", "published_at": t, "source": "mops", "title": "現金增資",
                 "body": None, "url": None, "detail_params": {"companyId": "8888"}}]

    def mops_detail(self, params):
        self.details += 1
        return "發行新股"


def test_collect_news_uses_mops_today_and_yesterday(repo):
    from engine.filters.runner import collect_news

    settings = load_settings("free")
    ex = MopsExchange()
    out = collect_news(settings, repo, ex, None, ["1101", "2330"], AS_OF)
    assert out["announcement_source"] == "mops"
    assert ex.days == [AS_OF - timedelta(days=1), AS_OF]
    assert out["collected"] == 2 and ex.details == 2  # 8888 不在名單、不抓明細
    collect_news(settings, repo, ex, None, ["1101", "2330"], AS_OF)
    assert ex.details == 2  # 已存在的訊息不重抓明細


def test_collect_news_falls_back_to_openapi(repo):
    from engine.filters.runner import collect_news

    out = collect_news(load_settings("free"), repo, FakeExchange(), None, ["1101", "2330"], AS_OF)
    assert out["announcement_source"] == "openapi" and out["collected"] == 2


class VShapeExchange(FakeExchange):
    """平盤 → 跌 15% → 反彈 5 天（第 4 天大漲 2%）。"""

    def taiex_month(self, month):
        vals = [20000.0] * 65 + [20000 * (1 - 0.15 * i / 20) for i in range(1, 21)]
        for r in (0.005, 0.004, 0.003, 0.02, 0.01):
            vals.append(vals[-1] * (1 + r))
        return [{"series": "taiex", "date": d.date(), "value": v} for d, v in zip(DATES, vals, strict=True)
                if d.month == month.month and d.year == month.year]


def test_filters_bearish_with_confirmed_rebound_warns_instead_of_block(repo):
    settings = load_settings("free")
    settings.filters["rebound"]["ftd"]["require_volume_up"] = False  # 假資料成交量固定
    result = run_filters(settings, repo, VShapeExchange(), AS_OF)
    assert result["light"] == "bearish"
    assert result["rebound"] == "confirmed" and result["regime"] == "rebound_confirmed"
    assert any(t.startswith("追蹤日") for t in result["rebound_evidence"])
    summary = screen_summary(repo, AS_OF)
    assert not any("大盤燈號偏空" in summary.get(s, {}).get("block", []) for s in STOCKS)
    assert all(any("反彈確認" in w for w in summary[s]["warn"]) for s in STOCKS)
    row = repo.market_row(AS_OF)
    assert row["rebound"]["state"] == "confirmed" and row["rebound"]["rally"]["day"] == 5
