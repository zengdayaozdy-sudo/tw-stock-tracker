"""集保股權分散表。分級 12–15 是 400,001 股以上，16 調整數，17 合計。"""

from __future__ import annotations

import csv
import hashlib
import io
import re
from collections.abc import Iterable
from datetime import date

from engine.sources.common import SourceError, parse_tw_date, to_number

HEADER = ["資料日期", "證券代號", "持股分級", "人數", "股數", "占集保庫存數比例%"]


def parse_distribution(text: str, min_level: int, *, expected: date | None = None) -> list[dict]:
    """核對資料日期與級距，缺值、重複和日期混用都不可當成真實持股。"""
    reader = csv.reader(io.StringIO(text.lstrip("\ufeff")))
    if [s.strip() for s in next(reader, [])] != HEADER:
        raise SourceError("集保股權分散表欄位不符")
    return _from_rows(reader, min_level, expected)


def _json_rows(payload: list[dict]) -> Iterable[list[str]]:
    if not isinstance(payload, list):
        raise SourceError("集保 OpenAPI 應回傳資料列")
    for item in payload:
        if not isinstance(item, dict) or len(item) != len(HEADER):
            raise SourceError("集保 OpenAPI 欄數不符")
        # 集保 JSON 的資料日期欄名有時保留了 CSV 的 BOM。
        row = {k.removeprefix("\ufeff"): v for k, v in item.items() if isinstance(k, str)}
        if row.keys() != set(HEADER) or not all(isinstance(v, str) for v in row.values()):
            raise SourceError("集保 OpenAPI 欄位或型別不符")
        yield [row[k] for k in HEADER]


def _from_rows(reader: Iterable[list[str]], min_level: int, expected: date | None) -> list[dict]:
    if not 1 <= min_level <= 15:
        raise ValueError("集保持股分級限 1 至 15")
    levels: dict[str, dict[int, float]] = {}
    day = expected
    for row in reader:
        if not row:
            continue
        if len(row) != len(HEADER):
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


def official_distribution(exchange) -> list[dict]:
    """週檔以集保官方 CSV 為主，下載或格式異常時才讀官方 JSON。"""
    cfg = exchange.settings.sources["tdcc"]
    level = cfg["major_holder_min_level"]
    try:
        return parse_distribution(exchange.http.get_text(cfg["holding_distribution"]), level)
    except (SourceError, UnicodeError, csv.Error) as exc:
        if re.search(r"\b(?:401|403|429)\b|驗證碼|拒絕|太過頻繁", str(exc)):
            raise
        data = exchange.http.get_json(cfg["holding_distribution_json"])
        return _from_rows(_json_rows(data), level, None)


def archive_distribution(exchange, day: date) -> list[dict]:
    cfg = exchange.settings.sources["tdcc"]
    early = cfg.get("early_files", {}).get(day.isoformat())
    if early is not None:
        key = early["format"]
        if key not in ("original_csv", "share_counts"):
            raise SourceError("集保固定歸檔格式未知")
        url = cfg[key].format(day=day.isoformat(), compact=day.strftime("%Y%m%d"))
        raw = exchange.http.get_bytes(url)
        if hashlib.sha256(raw).hexdigest() != early["sha256"]:
            raise SourceError("集保固定歸檔版本不符")
        if key == "share_counts":
            return _share_counts(raw, cfg["major_holder_min_level"], day)
        return parse_distribution(raw.decode("utf-8-sig"), cfg["major_holder_min_level"], expected=day)
    url = cfg["archive"].format(year=day.year, day=day.isoformat())
    raw = exchange.http.get_bytes(url)
    return parse_distribution(raw.decode("utf-8-sig"), cfg["major_holder_min_level"], expected=day)


def _share_counts(raw: bytes, min_level: int, day: date) -> list[dict]:
    """早期轉存檔列出 15 級人數與股數。比照同週開放資料，各級截至百分比小數兩位再加總。"""
    if not 1 <= min_level <= 15:
        raise ValueError("集保持股分級限 1 至 15")
    fields = ["code", "tp", "ts", "adj"] + [f"{k}{i}" for k in ("p", "s") for i in range(1, 16)]
    reader = csv.reader(io.StringIO(raw.decode("utf-8-sig")))
    if next(reader, []) != fields:
        raise SourceError("集保轉存檔欄位不符")
    seen = set()
    out = []
    for row in reader:
        if len(row) != len(fields):
            raise SourceError("集保轉存檔欄數不符")
        sid = row[0].strip()
        if not re.fullmatch(r"[1-9][0-9]{3}", sid):
            continue
        try:
            people, shares, adjustment, *values = map(int, row[1:])
        except ValueError as exc:
            raise SourceError("集保轉存檔數量異常") from exc
        counts, amounts = values[:15], values[15:]
        if (sid in seen or people <= 0 or shares <= 0 or min(values) < 0 or max(amounts) > shares
                or sum(counts) != people or sum(amounts) + adjustment != shares):
            raise SourceError(f"{sid} 集保轉存檔資料重複或股數、人數不符")
        seen.add(sid)
        pct = sum(n * 10000 // shares for n in amounts[min_level - 1:]) / 100
        if pct > 100:
            raise SourceError(f"{sid} 集保轉存檔大戶比例異常")
        out.append({"stock_id": sid, "date": day, "major_holder_pct": pct})
    if not out:
        raise SourceError("集保轉存檔沒有普通股資料")
    return out
