from datetime import date

import pytest

from engine.market_history import export_csv, restore_csv


def test_export_restore_only_two_series_and_fill_only(conn, tmp_path):
    path = tmp_path / "market-history.csv"
    conn.execute("INSERT INTO market_series (series,date,value) VALUES "
                 "('usd_twd','2026-12-31',33.145),('foreign_tx_oi','2026-12-31',-12500),"
                 "('taiex','2026-12-31',25000)")
    assert export_csv(conn, path) == 2
    with pytest.raises(FileExistsError):
        export_csv(conn, path)
    assert "taiex" not in path.read_text(encoding="utf-8-sig")
    conn.execute("DELETE FROM market_series WHERE series='foreign_tx_oi'")
    conn.execute("UPDATE market_series SET value=35 WHERE series='usd_twd'")
    assert restore_csv(conn, path) == 1
    assert restore_csv(conn, path) == 0
    assert conn.execute("SELECT series,date,value FROM market_series ORDER BY series").fetchall() == [
        ("foreign_tx_oi", date(2026, 12, 31), -12500), ("taiex", date(2026, 12, 31), 25000),
        ("usd_twd", date(2026, 12, 31), 35)]


@pytest.mark.parametrize("bad", ["other,2026-12-31,35", "usd_twd,2026-12-31,NaN", "usd_twd,2026-12-31,-1",
                                 "foreign_tx_oi,2026-12-31,3.2", "usd_twd,2026-02-30,33",
                                 "foreign_tx_oi,2026-12-30,-120"])
def test_rejects_entire_bad_archive_before_database_write(tmp_path, bad):
    path = tmp_path / "market-history.csv"
    path.write_text(f"series,date,value\nforeign_tx_oi,2026-12-30,-100\n{bad}\n", encoding="utf-8")
    with pytest.raises(ValueError):
        restore_csv(None, path)
