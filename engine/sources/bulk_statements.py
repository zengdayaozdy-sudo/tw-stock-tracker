"""公開資訊觀測站 t203sb02 同一季度大量申報。少量、晚報及缺漏公司沿用逐檔查詢。"""

from __future__ import annotations

import re
import tempfile
import zlib
from typing import BinaryIO
from zipfile import BadZipFile, ZipFile

from engine.sources.common import SourceError
from engine.sources.statements import Report, fetch_quarter, parse_report

MAX_ARCHIVE = 256 * 1024 * 1024
MAX_FILING = 12 * 1024 * 1024
# cr 合併、ir 個別。財報中的公司、季度、金額單位與期末平衡仍要通過單家公司相同的驗證。
_MEMBER = re.compile(r"tifrs-fr[12]-m[12]-[a-z]+-(cr|ir)-([1-9][0-9]{3})-([0-9]{4}Q[1-4])\.html")
_ERRORS = (BadZipFile, OSError, EOFError, zlib.error, RuntimeError, ValueError, NotImplementedError)


def parse_bulk(stream: BinaryIO, period: str, ids: set[str]) -> tuple[dict, list[str]]:
    """逐檔從記憶體讀取目標公司的申報，不將壓縮檔內容展開至硬碟。"""
    year, quarter = map(int, period.split("Q"))
    cache, errors = {}, []
    with ZipFile(stream) as archive:
        files = {}
        duplicates = set()
        if len(archive.filelist) > 15000:
            raise SourceError("財報整季檔的檔案數異常")
        for entry in archive.infolist():
            match = _MEMBER.fullmatch(entry.filename)
            if not match:
                continue
            kind, sid, tag = match.groups()
            if sid not in ids or tag != period:
                continue
            if sid in files:
                duplicates.add(sid)
            files[sid] = ("C" if kind == "cr" else "A", entry)
        for sid, (kind, entry) in sorted(files.items()):
            if sid in duplicates or not 0 < entry.file_size <= MAX_FILING or entry.flag_bits & 1:
                errors.append(f"{sid} {period} 報表重複或格式異常")
                continue
            try:
                with archive.open(entry) as f:
                    body = f.read(MAX_FILING + 1)
                if len(body) != entry.file_size:
                    raise SourceError("檔案大小異常")
                report = parse_report(body, sid, year, quarter)
            except _ERRORS as exc:
                errors.append(f"{sid} {period} {exc}")
                continue
            cache[sid, year, quarter, kind] = report
            if kind == "A":
                # 此公司於官方整季檔僅列個別財報，避免再發送一次查無合併報告的請求。
                cache[sid, year, quarter, "C"] = None
    return cache, errors


def prime_quarters(exchange, ids, period: str, cache: dict, warnings: list[str]) -> int:
    """僅預載本批缺少的報表。當季及累計差額需要的前一季都保留至同一批結束。"""
    if not ids or not hasattr(exchange, "settings"):
        return 0
    cfg = exchange.settings.sources["mops"]
    year, q = map(int, period.split("Q"))
    threshold = cfg["quarter_bulk_min_issuers"]

    def load(quarter, wanted):
        missing = {sid for sid in wanted if (sid, year, quarter, "C") not in cache}
        if not missing or len(missing) < threshold:
            return 0
        label = f"{year}Q{quarter}"
        url = cfg["quarter_bulk"].format(year=year, quarter=quarter)
        try:
            with tempfile.TemporaryFile() as tmp:
                exchange.http.download_zip(url, tmp, limit=MAX_ARCHIVE)
                reports, errors = parse_bulk(tmp, label, missing)
            if not reports:
                raise SourceError("找不到相符申報")
        except _ERRORS as exc:
            warnings.append(f"{label} 整季檔無法使用，改查個別申報 {exc}")
            return 0
        if errors:
            warnings.append(f"{label} 整季檔有 {len(errors)} 份異常，改查個別申報。{errors[0]}")
        cache.update(reports)
        return sum(r is not None for r in reports.values())

    added = load(q, ids)
    if q > 1:
        previous = set()
        for sid in ids:
            report: Report | None = cache.get((sid, year, q, "C")) or cache.get((sid, year, q, "A"))
            if report and not {"EPS", "IncomeAfterTaxes"} <= report.quarter.keys():
                previous.add(sid)
        added += load(q - 1, previous)
    return added


def bulk_quarters(exchange, ids, period: str, cache: dict, warnings: list[str]) -> list[dict]:
    """只回傳可直接組成單季數值的報表，未取得者留給原本的逐檔查詢。"""
    prime_quarters(exchange, ids, period, cache, warnings)
    year, q = map(int, period.split("Q"))
    rows = []
    for sid in ids:
        if (sid, year, q, "C") not in cache:
            continue
        try:
            rows.append(fetch_quarter(exchange, sid, period, cache, cache_only=True))
        except SourceError:
            # 同一家公司的年報和前三季申報類型必須相符。若不完整，逐檔重新查驗。
            for quarter in (q, q - 1):
                for kind in ("C", "A"):
                    cache.pop((sid, year, quarter, kind), None)
    return rows
