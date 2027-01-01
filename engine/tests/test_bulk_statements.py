"""公開資訊觀測站整季檔與逐公司查詢的相容性。"""

from datetime import date
from io import BytesIO
from zipfile import ZIP_DEFLATED, ZipFile

import httpx
import pytest

from engine.history import backfill
from engine.pipeline import refresh_financials
from engine.repository import Repository
from engine.sources import bulk_statements
from engine.sources.bulk_statements import bulk_quarters, parse_bulk
from engine.sources.common import SourceError
from engine.sources.statements import StatementUnavailable, fetch_quarter
from engine.tests.test_public_sources import exchange, xbrl
from engine.tests.test_repository import _stocks


def _name(sid="2330", q=3, kind="cr"):
    return f"tifrs-fr1-m1-ci-{kind}-{sid}-2025Q{q}.html"


def _zip(files):
    buf = BytesIO()
    with ZipFile(buf, "w", ZIP_DEFLATED) as archive:
        for name, body in files.items():
            archive.writestr(name, body)
    return buf.getvalue()


def _client(handler, threshold=2):
    ex = exchange(handler)
    ex.settings.sources["mops"]["quarter_bulk_min_issuers"] = threshold
    return ex


def test_bulk_consolidated_individual_year_end_and_previous_quarter_reuse():
    calls = []

    def handler(request):
        assert request.url.path == "/server-java/FileDownLoad"
        assert request.url.params["filePath"] == "/ifrs/2025/"
        name = request.url.params["fileName"]
        calls.append(name)
        q = int(name[-5])
        eps = "66.26" if q == 4 else "46.75"
        return httpx.Response(200, content=_zip({_name(q=q): xbrl(q, eps=eps),
                                                _name("2317", q, "ir"): xbrl(q, "2317", eps),
                                                _name("2317", q, "er"): b"unrelated"}))

    ex, cache, warnings = _client(handler), {}, []
    ids = ["2330", "2317"]
    rows = bulk_quarters(ex, ids, "2025Q4", cache, warnings)
    assert [r["metrics"]["EPS"] for r in rows] == [19.51, 19.51]
    assert all(r["metrics"]["IncomeAfterTaxes"] == 50_000 for r in rows)
    q3 = bulk_quarters(ex, ids, "2025Q3", cache, warnings)
    assert [r["metrics"]["EPS"] for r in q3] == [17.44, 17.44]
    assert calls == ["tifrs-2025Q4.zip", "tifrs-2025Q3.zip"] and not warnings


def test_small_gap_uses_single_company():
    def handler(request):
        assert request.url.path == "/server-java/t164sb01"
        return httpx.Response(200, content=xbrl())

    ex = _client(handler)
    assert bulk_quarters(ex, ["2330"], "2025Q3", {}, []) == []
    assert fetch_quarter(ex, "2330", "2025Q3")["metrics"]["EPS"] == 17.44


def test_mixed_reports_are_never_used_together():
    def handler(request):
        if "Q4" in request.url.params["fileName"]:
            files = {_name(q=4): xbrl(4)}
        else:
            files = {_name(kind="ir"): xbrl(3)}
        return httpx.Response(200, content=_zip(files))

    ex, cache = _client(handler, 1), {}
    assert bulk_quarters(ex, ["2330"], "2025Q4", cache, []) == []
    assert not cache


def test_missing_consolidated_prior_cannot_use_individual_as_a_substitute():
    calls = []

    def handler(request):
        params = request.url.params
        calls.append((params["SSEASON"], params["REPORT_ID"]))
        body = xbrl(4) if params["SSEASON"] == "4" else "檔案不存在!".encode("cp950")
        return httpx.Response(200, content=body)

    with pytest.raises(StatementUnavailable, match="同一報表類型"):
        fetch_quarter(_client(handler), "2330", "2025Q4")
    assert calls == [("4", "C"), ("3", "C")]


@pytest.mark.parametrize(("season", "unavailable", "pending"), [(4, True, 0), (4, False, 1), (3, True, 1)])
def test_missing_old_quarter_does_not_block_other_symbols(conn, monkeypatch, season, unavailable, pending):
    repo = Repository(conn)
    _stocks(repo)
    when = date(2025, 12, 31) if season == 4 else date(2026, 9, 30)
    monkeypatch.setattr("engine.history._calendar", lambda *_: [when])
    monkeypatch.setattr("engine.history._jobs", lambda *_: [("quarter", "", when, when)])

    def fail(*_args, **_kwargs):
        if unavailable:
            raise StatementUnavailable("未提供同一報表類型")
        raise SourceError("上游中斷")

    monkeypatch.setattr("engine.sources.statements.fetch_quarter", fail)
    result = backfill(repo, _client(None), ["2330"], 5, date(2026, 12, 31), auto=True)
    assert result["pending"] == pending and result["warning_count"] == 1
    assert repo.latest_period("2330", "quarter") is None


def test_case_conflicts_wrong_period_company_and_unsafe_paths_excluded(monkeypatch):
    body = _zip({_name(): xbrl(), _name(kind="ir"): xbrl(),
                 _name("2317"): xbrl(sid="2317"), _name("2317", kind="er"): b"unrelated",
                 _name("2603"): xbrl(sid="2330"), _name("2454", 4): xbrl(4, "2454"),
                 "../" + _name("3030"): xbrl(sid="3030")})
    cache, warnings = parse_bulk(BytesIO(body), "2025Q3", {"2330", "2317", "2603", "2454", "3030"})
    assert list(cache) == [("2317", 2025, 3, "C")]
    assert len(warnings) == 2
    monkeypatch.setattr(bulk_statements, "MAX_FILING", 16)
    assert not parse_bulk(BytesIO(body), "2025Q3", {"2317"})[0]


@pytest.mark.parametrize("payload", [b"", b"not zip", b"PK\x03\x04damaged", _zip({_name(q=4): xbrl(4)})])
def test_unavailable_bulk_falls_back(payload):
    def handler(request):
        if request.url.path.endswith("FileDownLoad"):
            return httpx.Response(200, content=payload)
        return httpx.Response(200, content=xbrl())

    ex, cache, warnings = _client(handler, 1), {}, []
    assert bulk_quarters(ex, ["2330"], "2025Q3", cache, warnings) == []
    assert len(warnings) == 1 and "改查個別申報" in warnings[0]
    assert fetch_quarter(ex, "2330", "2025Q3", cache)["metrics"]["EPS"] == 17.44


@pytest.mark.parametrize("size", [None, "1000"])
def test_download_limit_applies_even_without_content_length(size):
    headers = {"Content-Length": size} if size else {}
    stream = httpx.ByteStream(b"PK\x03\x04" + b"A" * 68)
    ex = _client(lambda _: httpx.Response(200, stream=stream, headers=headers))
    with pytest.raises(SourceError, match="大小上限"):
        ex.http.download_zip("https://example.test/f.zip", BytesIO(), limit=24)


def test_refresh_partial_archive_only_fetches_remaining_and_preserves_previous(conn, monkeypatch):
    repo = Repository(conn)
    _stocks(repo)
    repo.upsert("financials", [{"stock_id": "2330", "period_type": "quarter", "period": "2025Q3",
                               "published_date": date(2025, 11, 25), "metrics": {"EPS": 0}}])
    calls = []

    def handler(request):
        if request.url.path.endswith("FileDownLoad"):
            calls.append("整批")
            return httpx.Response(200, content=_zip({_name(): xbrl()}))
        sid = request.url.params["CO_ID"]
        calls.append(sid)
        return httpx.Response(200, content=xbrl(sid=sid))

    monkeypatch.setattr("engine.pipeline.fill_month", lambda *args, **kwargs: 0)
    ex, warnings = _client(handler), []
    ids, d = ["2330", "2317"], date(2025, 11, 27)
    assert refresh_financials(repo, ex, ids, d, warnings) == 2
    assert refresh_financials(repo, ex, ids, d, warnings) == 0
    assert calls == ["整批", "2317"] and not warnings
    row = repo.financials_as_of("2330", d, "quarter")[-1]
    assert row["published_date"] == date(2025, 11, 25) and row["metrics"]["EPS"] == 0
    assert row["metrics"]["TotalAssets"] == 10_000_000
