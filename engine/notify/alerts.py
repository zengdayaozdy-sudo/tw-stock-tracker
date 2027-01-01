"""系統警告（第 9 節）：資料抓取失敗、完整性檢查未過、排程未執行、盤中監控停止。

只讀排程紀錄，所以任何步驟失敗後都能在最後補送警告。
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta

from engine.config import TZ, Settings
from engine.repository import Repository

STEP_LABELS = {
    "fetch": "資料抓取", "liquidity": "流動性過濾", "news": "消息面排雷", "score": "評分",
    "filters": "濾網", "signals": "買進訊號", "notify": "LINE 報告", "backfill": "歷史回補",
    "holdings": "持股檢查", "holders": "股權分散表", "summary": "盤勢總結",
}
MONITOR_JOB = "monitor_heartbeat"
MARKET_CLOSE = time(13, 30)


def previous_weekday(d: date) -> date:
    d -= timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def collect_alerts(settings: Settings, repo: Repository, as_of: date, now: datetime | None = None) -> list[str]:
    now = now or datetime.now(TZ)
    alerts: list[str] = []
    jobs = {j["job"]: j for j in repo.jobs_on(as_of)}
    fetch = jobs.get("fetch")
    market_open = True

    weekend = as_of.weekday() >= 5
    if fetch is None and not weekend:
        alerts.append(f"排程未執行：{as_of} 尚未抓取資料")
    elif fetch is None:
        market_open = False
    elif fetch["status"] == "skipped":
        market_open = False
    elif fetch["status"] == "failed":
        alerts.append(f"資料抓取失敗：{str(fetch['detail'].get('error', ''))[:200]}")
    elif fetch["status"] == "running":
        started = fetch.get("started_at")
        elapsed = f"已執行 {int((now - started).total_seconds() // 60)} 分鐘，" if started else ""
        alerts.append(f"資料抓取未完成（{elapsed}可能逾時或中斷），請到 GitHub Actions 看該次執行的錯誤")
    else:
        quality = fetch["detail"].get("quality") or {}
        if quality.get("ok") is False:
            errors = "；".join((quality.get("errors") or [])[:5])
            alerts.append(f"資料完整性檢查未通過，今日暫停訊號：{errors}")

    for name, job in sorted(jobs.items()):
        if name == "fetch" or name not in STEP_LABELS:
            continue
        if job["status"] == "failed":
            alerts.append(f"{STEP_LABELS[name]}步驟失敗：{str(job['detail'].get('error', ''))[:200]}")

    # 前一個平日完全沒有執行紀錄＝排程沒跑（休市日也會留下 skipped 紀錄）
    prev = previous_weekday(as_of)
    if not weekend and not repo.jobs_on(prev):
        alerts.append(f"排程未執行：前一個交易日 {prev} 沒有任何執行紀錄")

    for name in ("fetch", "filters"):
        job = jobs.get(name) or {}
        detail = job.get("detail") or {}
        warnings = (detail.get("quality") or {}).get("warnings", []) if name == "fetch" else detail.get("warnings", [])
        missing_words = ("讀取失敗", "補抓失敗", "季報未更新", "未取得", "無法核對", "抓取失敗",
                         "查無美股", "無月營收", "檔外資持股比例")
        missed = [w for w in warnings if any(t in w for t in missing_words)]
        if missed:
            alerts.append(f"{STEP_LABELS[name]}有 {len(missed)} 項資料缺漏，{missed[0][:120]}")

    # 盤中停損監控心跳（第 8 階段啟用後才檢查）
    last = repo.last_heartbeat(MONITOR_JOB)
    if market_open and last is not None and now.date() == as_of and now.time() >= MARKET_CLOSE:
        max_age = timedelta(minutes=settings.notify["alerts"]["heartbeat_max_age_minutes"])
        close_at = datetime.combine(as_of, MARKET_CLOSE, tzinfo=TZ)
        if last < close_at - max_age:
            alerts.append(f"盤中停損監控可能已停止：最後心跳 {last.astimezone(TZ):%m/%d %H:%M}")
    return alerts


def alert_message(as_of: date, alerts: list[str]) -> str:
    return "\n".join([f"【系統警告】{as_of:%Y/%m/%d}", *(f"・{a}" for a in alerts)])
