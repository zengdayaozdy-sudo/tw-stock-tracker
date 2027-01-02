"""資料來源共用工具：HTTP 重試、數字與民國日期轉換、統一資料格式。"""

from __future__ import annotations

import logging
import math
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from typing import Any, BinaryIO
from urllib.parse import urlsplit

import httpx

log = logging.getLogger(__name__)


class SourceError(RuntimeError):
    """外部資料來源錯誤。"""


def to_number(value: Any) -> float | None:
    """將 '1,234.5'、'--'、'' 等字串轉成數字；無法轉換回傳 None。"""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value) if math.isfinite(value) else None
    text = str(value).strip().replace(",", "").replace("+", "")
    if text in {"", "-", "--", "---", "N/A", "X", "除權息", "除息", "除權"}:
        return None
    try:
        n = float(text)
        return n if math.isfinite(n) else None
    except ValueError:
        return None


def to_int(value: Any) -> int | None:
    n = to_number(value)
    return None if n is None else round(n)


def parse_tw_date(value: Any) -> date | None:
    """支援 '1141107'、'114/11/07'、'2025-11-07'、'20251107'。"""
    if value is None:
        return None
    text = str(value).strip()
    match = re.fullmatch(r"(\d{3,4})[/年-](\d{1,2})[/月-](\d{1,2})日?", text)
    if not match:
        match = re.fullmatch(r"(\d{3,4})(\d{2})(\d{2})", text)
    if match:
        y, m, d = match.groups()
        try:
            return date(int(y) + (1911 if len(y) == 3 else 0), int(m), int(d))
        except ValueError:
            return None
    return None


def pick(row: dict[str, Any], *keys: str) -> Any:
    """依序嘗試多個欄位名稱，回傳第一個存在的值（因應官方欄位改名）。"""
    for k in keys:
        if k in row and row[k] not in (None, ""):
            return row[k]
    return None


@dataclass
class HttpClient:
    timeout: float = 30
    max_retries: int = 4
    backoff_base: float = 2
    user_agent: str = "tw-stock-tracker/0.1"
    sleep: Callable[[float], None] = time.sleep
    transport: httpx.BaseTransport | None = None
    min_intervals: dict[str, float] = field(default_factory=dict)
    _last_request: dict[str, float] = field(default_factory=dict, init=False, repr=False)
    _client: httpx.Client | None = field(default=None, init=False, repr=False)

    @classmethod
    def from_settings(cls, http_cfg: dict[str, Any]) -> HttpClient:
        return cls(
            timeout=http_cfg.get("timeout_seconds", 30),
            max_retries=http_cfg.get("max_retries", 4),
            backoff_base=http_cfg.get("backoff_base_seconds", 2),
            user_agent=http_cfg.get("user_agent", "tw-stock-tracker/0.1"),
            min_intervals=http_cfg.get("min_intervals", {}),
        )

    @property
    def client(self) -> httpx.Client:
        if self._client is None:
            self._client = httpx.Client(
                timeout=self.timeout,
                headers={"User-Agent": self.user_agent},
                transport=self.transport,
                follow_redirects=True,
            )
        return self._client

    def get_json(self, url: str, params: dict[str, Any] | None = None) -> Any:
        return self._get(url, params, lambda r: r.json())

    def get_text(self, url: str, params: dict[str, Any] | None = None) -> str:
        return self._get(url, params, lambda r: r.text)

    def get_bytes(self, url: str, params: dict[str, Any] | None = None) -> bytes:
        return self._get(url, params, lambda r: r.content)

    def _throttle(self, host: str | None) -> None:
        if host and host in self.min_intervals:
            remaining = self._last_request.get(host, 0) + self.min_intervals[host] - time.monotonic()
            if remaining > 0:
                self.sleep(remaining)
            self._last_request[host] = time.monotonic()

    def download_zip(self, url: str, out: BinaryIO, *, limit: int) -> None:
        """整季檔直接寫入暫存，不把上百 MB 留在記憶體。單次失敗交由呼叫者切回個別申報。"""
        self._throttle(urlsplit(url).hostname)
        try:
            with self.client.stream("GET", url) as resp:
                resp.raise_for_status()
                if (to_number(resp.headers.get("content-length")) or 0) > limit:
                    raise SourceError("整季壓縮檔超過大小上限")
                for chunk in resp.iter_bytes(chunk_size=512 * 1024):
                    if not out.tell() and not chunk.startswith(b"PK\x03\x04"):
                        raise SourceError("整季檔未提供有效 ZIP")
                    if out.tell() + len(chunk) > limit:
                        raise SourceError("整季壓縮檔超過大小上限")
                    out.write(chunk)
                if not out.tell():
                    raise SourceError("整季檔無資料")
                out.seek(0)
        except (httpx.HTTPError, OSError) as exc:
            raise SourceError(f"整季檔下載失敗 {exc}") from exc

    def post_json(self, url: str, payload: dict[str, Any]) -> Any:
        """POST JSON 並解析 JSON 回應（公開資訊觀測站新版 API）。"""
        return self._get(url, None, lambda r: r.json(), payload=payload)

    def post_form(self, url: str, fields: dict[str, str]) -> str:
        """查詢公開表單。資料源拒絕或限流時交由下次更新再試。"""
        self._throttle(urlsplit(url).hostname)
        try:
            resp = self.client.post(url, data=fields)
            resp.raise_for_status()
            return resp.text
        except httpx.HTTPError as exc:
            raise SourceError(f"公開表單請求失敗 {exc}") from exc

    def _get(self, url: str, params: dict[str, Any] | None, parse: Callable[[httpx.Response], Any],
             payload: dict[str, Any] | None = None) -> Any:
        last_error: Exception | None = None
        host = urlsplit(url).hostname
        for attempt in range(self.max_retries + 1):
            try:
                self._throttle(host)
                if payload is not None:
                    resp = self.client.post(url, json=payload)
                else:
                    resp = self.client.get(url, params=params)
                if resp.status_code == 429 or resp.status_code >= 500:
                    raise SourceError(f"HTTP {resp.status_code}")
                resp.raise_for_status()
                return parse(resp)  # 解析失敗（ValueError）也重試
            except (httpx.HTTPError, SourceError, ValueError) as e:
                last_error = e
                if isinstance(e, httpx.HTTPStatusError) and 400 <= e.response.status_code < 500:
                    break
                if attempt < self.max_retries:
                    wait = self.backoff_base * (2**attempt)
                    log.warning("請求失敗（%s），%.0f 秒後重試：%s", type(e).__name__, wait, host)
                    self.sleep(wait)
        raise SourceError(f"請求失敗：{url}（{last_error}）")
