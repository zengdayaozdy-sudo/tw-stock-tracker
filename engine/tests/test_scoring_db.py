import json
from datetime import date

from engine.config import load_settings
from engine.repository import Repository
from engine.scoring.loader import load_frames, load_groups, save_scores
from engine.scoring.model import score_universe
from engine.tests.test_scoring import AS_OF, frames


def _insert(repo: Repository, sid: str, drift: float, seed: int, growth: float):
    f = frames(sid, drift, foreign=100_000 * (1 if drift > 0 else -1), growth=growth, seed=seed)
    repo.upsert_stocks([{"stock_id": sid, "name": sid, "market": "twse", "industry": "半導體業"}])
    repo.upsert("daily_prices", [
        {"stock_id": sid, "date": d.date(), **{k: float(v) for k, v in row.items()}, "turnover": None}
        for d, row in f.prices.iterrows()
    ])
    repo.upsert("valuations", [
        {"stock_id": sid, "date": d.date(), "pe": 15.0, "pb": 2.0, "dividend_yield": 3.0} for d in f.prices.index
    ])
    repo.upsert_chips([
        {"stock_id": sid, "date": d.date(), "foreign_net": int(r.foreign_net), "trust_net": int(r.trust_net),
         "margin_balance": int(r.margin_balance)}
        for d, r in f.chips.iterrows()
    ])
    repo.upsert("financials", [{"stock_id": sid, **row} for row in f.financials.to_dict("records")])


def test_score_from_database(conn):
    repo = Repository(conn)
    for i, (sid, drift, growth) in enumerate([("1111", 0.002, 0.02), ("2222", -0.002, -0.01), ("3333", 0.0, 0.0)]):
        _insert(repo, sid, drift, i + 1, growth)
    with conn.cursor() as cur:
        cur.execute("INSERT INTO groups (name, kind) VALUES ('測試族群', 'custom') RETURNING group_id")
        gid = cur.fetchone()[0]
        cur.executemany("INSERT INTO group_members VALUES (%s, %s)", [(gid, s) for s in ("1111", "2222", "3333")])
    conn.commit()

    settings = load_settings("free")
    ids = ["1111", "2222", "3333"]
    frames_ = load_frames(repo, ids, AS_OF, settings.scoring["lookback_years"])
    assert len(frames_["1111"].prices) > 800
    # 載入時就排除未公布的月營收
    assert frames_["1111"].financials["published_date"].max() <= AS_OF

    results = score_universe(settings, frames_, load_groups(repo), AS_OF)
    assert save_scores(repo, results) == 6
    conn.commit()
    with conn.cursor() as cur:
        cur.execute("SELECT stock_id, horizon, total, status, breakdown FROM scores WHERE date = %s ORDER BY 1, 2",
                    (AS_OF,))
        rows = cur.fetchall()
    assert len(rows) == 6
    totals = {(s, h): float(t) for s, h, t, _st, _b in rows}
    assert totals[("1111", "short")] > totals[("2222", "short")]
    breakdown = rows[0][4] if isinstance(rows[0][4], dict) else json.loads(rows[0][4])
    assert breakdown["peers"] == ids
    # 重跑同一天不會重複
    save_scores(repo, results)
    assert repo.count_rows("scores", AS_OF) == 6


def test_score_before_revenue_published(conn):
    repo = Repository(conn)
    _insert(repo, "1111", 0.002, 1, 0.02)
    conn.commit()
    f = load_frames(repo, ["1111"], date(2026, 11, 6), 3)["1111"]
    assert "2026-10" not in set(f.financials["period"])  # 2026-11-10 才公布


def test_listed_history_starts_at_listing_and_excludes_delisted_days(conn):
    repo = Repository(conn)
    sid = "1111"
    listed = date(2026, 1, 5)
    delisted = date(2026, 1, 7)
    repo.upsert_stocks([{"stock_id": sid, "name": "測試", "market": "twse", "listed_date": listed}])
    conn.execute("UPDATE stocks SET delisted_date=%s WHERE stock_id=%s", (delisted, sid))
    for day in (date(2026, 1, 2), listed, date(2026, 1, 6), delisted):
        row = {"stock_id": sid, "date": day}
        repo.upsert("daily_prices", [{**row, "close": 100}])
        repo.upsert("valuations", [{**row, "pb": 1}])
        repo.upsert_chips([{**row, "margin_balance": 42}])
    f = load_frames(repo, [sid], AS_OF, 3)[sid]
    for df in (f.prices, f.valuations, f.chips):
        assert list(df.index.date) == [listed, date(2026, 1, 6)]
    assert load_frames(repo, [sid], date(2026, 1, 2), 3)[sid].prices.empty
    assert len(repo.closes([sid], date(2026, 1, 1), AS_OF)) == 2
    assert len(repo.price_panel([sid], date(2026, 1, 1), AS_OF)) == 2
    # 仍保留原始行情，供日後獨立研究不同交易市場。
    assert conn.execute("SELECT count(*) FROM daily_prices WHERE stock_id=%s", (sid,)).fetchone()[0] == 4
