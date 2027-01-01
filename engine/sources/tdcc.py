"""集保股權分散表。分級 12–15 是 400,001 股以上，16 調整數，17 合計。"""

from __future__ import annotations

import csv
import io
from datetime import date

from engine.sources.common import SourceError, parse_tw_date, to_number

HEADER = ["資料日期", "證券代號", "持股分級", "人數", "股數", "占集保庫存數比例%"]


def parse_distribution(text: str, min_level: int, *, expected: date | None = None) -> list[dict]:
    """核對資料日期與級距，缺值、重複和日期混用都不可當成真實持股。"""
    if not 1 <= min_level <= 15:
        raise ValueError("集保持股分級限 1 至 15")
    reader = csv.reader(io.StringIO(text.lstrip("\ufeff")))
    if [s.strip() for s in next(reader, [])] != HEADER:
        raise SourceError("集保股權分散表欄位不符")
    levels: dict[str, dict[int, float]] = {}
    day = expected
    for row in reader:
        if not row:
            continue
        if len(row) < 6:
            raise SourceError("集保股權分散表資料列不完整")
        sid = row[1].strip()
        if not (len(sid) == 4 and sid.isdigit() and not sid.startswith("0")):
            continue
        d = parse_tw_date(row[0])
        if d is None or (day and day != d):
            raise SourceError("集保股權分散表日期不符")
        day = d
        level = to_number(row[2])
        if level is None or not level.is_integer() or not 1 <= level <= 17:
            raise SourceError("集保持股分級異常")
        if level < min_level or level == 16:
            continue
        pct = to_number(row[5])
        values = levels.setdefault(sid, {})
        if pct is None or not 0 <= pct <= 100 or level in values:
            raise SourceError("集保持股比例缺漏、超界或級距重複")
        values[int(level)] = pct
    if not levels:
        raise SourceError("集保查無股票持股分級")
    rows = []
    required = set(range(min_level, 16))
    for sid, values in sorted(levels.items()):
        if values.get(17) != 100 or not required.issubset(values):
            raise SourceError("集保股權分散表缺少級距或合計不符")
        pct = round(sum(values[k] for k in required), 2)
        if pct > 100:
            raise SourceError("集保大戶比例超出範圍")
        rows.append({"stock_id": sid, "date": day, "major_holder_pct": pct})
    return rows


def archive_distribution(exchange, day: date) -> list[dict]:
    cfg = exchange.settings.sources["tdcc"]
    url = cfg["archive"].format(year=day.year, day=day.isoformat())
    raw = exchange.http.get_bytes(url)
    return parse_distribution(raw.decode("utf-8-sig"), cfg["major_holder_min_level"], expected=day)
