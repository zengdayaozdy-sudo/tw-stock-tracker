"""只在正式評分讀取 Finnhub。判讀原始標題與已公布數字，保存當次可見的中文依據。"""

from __future__ import annotations

import math
import os
import re
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx

from engine.config import TZ
from engine.scoring.model import ScoreResult

NY = ZoneInfo("America/New_York")
SESSIONS = {"bmo": "盤前", "amc": "盤後", "dmh": "盤中"}


def fetch_sources(cfg: dict, symbols: list[str], now: datetime, key: str) -> tuple[dict, list[str]]:
    """只傳送美股代號及日期，不上傳台股清單、持股或成本。各來源分別降級。"""
    today = now.astimezone(NY).date()
    start = (now - timedelta(hours=cfg["lookback_hours"])).astimezone(NY).date()
    calls = {
        "財報": ("calendar/earnings", {"from": today - timedelta(days=cfg["results_days"] - 1),
                                     "to": today + timedelta(days=cfg["pending_days"])}),
        "市場": ("news", {"category": "general"}),
        **{s: ("company-news", {"symbol": s, "from": start, "to": today}) for s in symbols},
    }
    data, warnings = {}, []
    with httpx.Client(base_url="https://finnhub.io/api/v1/", headers={"X-Finnhub-Token": key}, timeout=6) as client:
        for source, (path, params) in calls.items():
            try:
                resp = client.get(path, params=params)
                if resp.status_code in (401, 429):
                    warnings.append("金鑰失效" if resp.status_code == 401 else "查詢達上限")
                    break
                resp.raise_for_status()
                rows = resp.json()
                if source == "財報":
                    rows = rows.get("earningsCalendar") if isinstance(rows, dict) else None
                if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
                    raise ValueError
                data[source] = rows
            except (httpx.HTTPError, ValueError):
                warnings.append(f"{source}資料暫時無法取得")
    return data, warnings


def news_events(cfg: dict, rows: list[dict], now: datetime) -> dict:
    """同公司同類事件只取最新一則，不因轉載重複計分。混合訊號不硬判多空。"""
    names = {s: re.compile(r"\b(?:" + "|".join(map(re.escape, link["aliases"])) + r")\b", re.I)
             for s, link in cfg["links"].items()}
    latest = {}
    for row in rows:
        title, ts = row.get("headline"), row.get("datetime")
        if not isinstance(title, str) or len(title) > 600 or not isinstance(ts, int):
            continue
        if not now.timestamp() - cfg["lookback_hours"] * 3600 <= ts <= now.timestamp():
            continue
        if re.search(cfg["uncertain"], title, re.I):
            continue
        companies = [(s, m) for s, pattern in names.items() if (m := pattern.search(title))]
        if len(companies) != 1:
            continue
        symbol, match = companies[0]
        # 主詞必須緊接事件動詞，避免將「某供應商下修財測」算成美股公司本身。
        clause = title[match.end():].lstrip()
        rules = [rule for rule in cfg["news_rules"] if re.match(rule["pattern"], clause, re.I)]
        if len(rules) != 1 or sum(bool(re.search(r["pattern"], title, re.I)) for r in cfg["news_rules"]) != 1:
            continue
        rule = rules[0]
        k = (symbol, rule["label"])
        if k not in latest or latest[k]["time"] < ts:
            url = row.get("url")
            latest[k] = {"type": "news", "symbol": symbol, "sign": rule["sign"], "time": ts,
                         "label": rule["label"], "url": url if isinstance(url, str) and url.startswith("https://") else None}
    events = {}
    for symbol in names:
        hits = [v for (s, _), v in latest.items() if s == symbol]
        if hits and len({e["sign"] for e in hits}) == 1:
            events[symbol] = max(hits, key=lambda e: e["time"])
    return events


def _number(x) -> bool:
    return type(x) in (float, int) and abs(x) < 1e12 and math.isfinite(x)


def financial_events(cfg: dict, rows: list[dict], now: datetime) -> dict:
    today = now.astimezone(NY).date()
    events = {}
    for row in rows:
        symbol = row.get("symbol")
        if not isinstance(symbol, str) or symbol not in cfg["links"]:
            continue
        try:
            day = date.fromisoformat(str(row.get("date")))
        except ValueError:
            continue
        diff = (day - today).days
        if not -cfg["results_days"] < diff <= cfg["pending_days"]:
            continue
        session = SESSIONS.get(str(row.get("hour")), "時段未定")
        label = f"美東 {day:%m/%d} {session}"
        actual, estimate = row.get("epsActual"), row.get("epsEstimate")
        if diff > 0 or (diff == 0 and actual is None and row.get("revenueActual") is None):
            event = {"type": "pending", "sign": -1, "label": label + "預計公布財報"}
        elif _number(actual) and _number(estimate) and abs(estimate) >= 1e-9:
            surprise = (actual - estimate) / abs(estimate)
            if abs(surprise) + 1e-10 < cfg["surprise"]:
                continue
            desc = "高於" if surprise > 0 else "低於"
            event = {"type": "earnings", "sign": 1 if surprise > 0 else -1,
                     "label": f"{label}每股盈餘 {actual:g}，{desc}預估 {estimate:g}（{surprise:+.1%}）"}
        else:
            continue
        # 同一公司、同一公告只算一次，優先採用可核對的實際數字。
        event.update(symbol=symbol, date=day.isoformat())
        if symbol not in events or (event["type"] == "earnings", event["date"]) > (
                events[symbol]["type"] == "earnings", events[symbol]["date"]):
            events[symbol] = event
    return events


def evaluate(cfg: dict, data: dict, ids: set[str], now: datetime) -> dict[str, list[dict]]:
    stories = [row for key, rows in data.items() if key != "財報" for row in rows]
    events = [*news_events(cfg, stories, now).values(), *financial_events(cfg, data.get("財報", []), now).values()]
    impacts = {}
    for event in events:
        link = cfg["links"][event["symbol"]]
        direct = set(link.get("direct", []))
        for sid in (direct | set(link.get("related", []))) & ids:
            scope = "同公司" if sid in direct else "產業連動"
            impacts.setdefault(sid, []).append({**event, "direct": sid in direct,
                                                "reason": f"{scope}・{link['name']}{event['label']}"})
    return impacts


def apply_events(result: ScoreResult, events: list[dict], cfg: dict, observed: str) -> None:
    if result.status != "ok" or result.total is None or not events:
        return
    points = cfg["points"][result.horizon]
    base = result.breakdown.get("finnhub", {}).get("base", result.total)
    changes, blocked = [], []
    for e in events:
        weight = cfg["direct_weight" if e["direct"] else "related_weight"]
        changes.append({**e, "points": e["sign"] * weight * points[e["type"]]})
        if e["direct"] and ((e["type"] == "pending" and cfg["block_direct_pending"]) or
                            (e["type"] == "earnings" and e["sign"] < 0 and cfg["block_direct_miss"])):
            blocked.append(e["reason"])

    def total(include_pending: bool) -> float:
        raw = sum(e["points"] for e in changes if include_pending or e["type"] != "pending")
        delta = max(-points["cap"], min(points["cap"], raw))
        return round(max(0, min(100, base + delta)), 2)

    result.total = total(True)
    result.breakdown["finnhub"] = {
        "base": base, "delta": round(result.total - base, 2), "observed": observed,
        "exit_total": total(False), "block": blocked, "events": changes,
    }


def score_events(repo, results: list[ScoreResult], cfg: dict, as_of: date, now: datetime | None = None) -> dict:
    """盤後及晚間更新；歷史重跑只重用當天已觀測的資料，絕不以今天的財報倒填。"""
    if not cfg.get("enabled") or not results:
        return {"status": "停用或沒有評分標的"}
    now = (now or datetime.now(TZ)).astimezone(TZ)
    ids = {r.stock_id for r in results}
    symbols = [s for s, link in cfg["links"].items()
               if ids.intersection(link.get("direct", []) + link.get("related", []))]
    key = os.getenv("FINNHUB_API_KEY", "").strip()
    current = now.date() == as_of or (now.hour < 8 and now.date() == as_of + timedelta(days=1))
    data, warnings = {}, []
    if current and key and symbols:
        data, warnings = fetch_sources(cfg, symbols, now, key)
    elif current and not key:
        warnings.append("未設定 Finnhub 金鑰")
    impacts = evaluate(cfg, data, ids, now)
    previous = repo.score_rows(as_of, sorted(ids)) if not data or warnings else {}
    affected = set()
    for r in results:
        saved = previous.get((r.stock_id, r.horizon), {}).get("breakdown", {}).get("finnhub", {})
        if not data:
            if saved and r.total is not None:
                apply_events(r, saved["events"], cfg, saved["observed"])
        else:
            events = list(impacts.get(r.stock_id, []))
            for e in saved.get("events", []):
                missing = ("財報" not in data if e["type"] != "news" else
                           (e["symbol"] not in data and "市場" not in data))
                if missing:
                    events.append(e)
            apply_events(r, events, cfg, now.isoformat())
        if "finnhub" in r.breakdown:
            affected.add(r.stock_id)
    return {"status": "已更新" if data else "只用當日既有紀錄", "affected": len(affected),
            "sources": list(data), "warnings": warnings}


if __name__ == "__main__":
    from engine.config import load_settings

    config = load_settings().scoring["finnhub"]
    stamp = datetime.now(TZ)
    sources, errors = fetch_sources(config, list(config["links"]), stamp, os.environ["FINNHUB_API_KEY"])
    tracked = {s for link in config["links"].values() for s in link.get("direct", []) + link.get("related", [])}
    print("資料筆數", {k: len(v) for k, v in sources.items()})
    print("本次符合國際事件規則的台股數", len(evaluate(config, sources, tracked, stamp)))
    if errors:
        raise SystemExit("、".join(errors))
