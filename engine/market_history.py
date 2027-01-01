"""匯出與還原免費查詢期間有限的市場序列，不含個人自選股或交易。"""

from __future__ import annotations

import argparse
import csv
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

from engine.db import connect

SERIES = ("usd_twd", "foreign_tx_oi")
HEADER = ["series", "date", "value"]


def export_csv(conn, path: Path) -> int:
    rows = conn.execute("SELECT series,date,value FROM market_series WHERE series=ANY(%s) ORDER BY date,series",
                        (list(SERIES),)).fetchall()
    if not rows:
        raise ValueError("沒有可備份的匯率或期貨資料")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(HEADER)
        writer.writerows(rows)
    return len(rows)


def restore_csv(conn, path: Path) -> int:
    values = {}
    with path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.reader(f)
        if next(reader, []) != HEADER:
            raise ValueError("備份欄位不符")
        for series, day, raw in reader:
            try:
                d, v = date.fromisoformat(day), Decimal(raw)
            except (ValueError, InvalidOperation) as exc:
                raise ValueError(f"備份第 {reader.line_num} 行格式錯誤") from exc
            if series not in SERIES or not v.is_finite() or (series == "usd_twd" and v <= 0) or (
                series == "foreign_tx_oi" and v != v.to_integral_value()
            ) or (series, d) in values:
                raise ValueError(f"備份第 {reader.line_num} 行資料不符或重複")
            values[series, d] = v
    if not values:
        raise ValueError("備份沒有資料")
    with conn.cursor() as cur:
        cur.executemany("INSERT INTO market_series(series,date,value) VALUES (%s,%s,%s) "
                        "ON CONFLICT (series,date) DO NOTHING",
                        [(s, d, v) for (s, d), v in values.items()])
        return cur.rowcount


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("export", "restore"))
    parser.add_argument("path", type=Path)
    args = parser.parse_args()
    with connect() as conn:
        if args.operation == "export":
            conn.execute("SET TRANSACTION READ ONLY")
            print(f"已匯出 {export_csv(conn, args.path)} 筆匯率與外資台指期資料")
        else:
            print(f"已補入 {restore_csv(conn, args.path)} 筆原先缺少的觀測")


if __name__ == "__main__":
    main()
