"""Finnhub 歷史事件對照。絕不在交易模擬中呼叫即時 API 或寫入正式評分。"""

from __future__ import annotations

import argparse
import gzip
import json
from bisect import bisect_left, bisect_right
from collections import Counter
from datetime import date, datetime, time
from pathlib import Path

from engine.backtest.plan import Planner
from engine.backtest.runner import apply_overrides, load_context
from engine.backtest.weekly import replay
from engine.config import TZ, load_settings
from engine.scoring.finnhub import NY, evaluate


def instant(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        raise ValueError("事件時間必須附時區")
    return dt


def visible_releases(releases: list[dict], at: datetime, calendar_proxy: bool = False) -> list[dict]:
    """actual 必須等公告。缺少事前日程證據時，只在獨立的假設情境使用事後日期。"""
    rows = []
    for r in releases:
        published = instant(r["published_at"])
        day = published.astimezone(NY).date().isoformat()
        row = {"symbol": r["symbol"], "date": day, "hour": r.get("hour")}
        if published <= at:
            if r.get("epsActual") is not None:
                rows.append(dict(row, epsActual=r["epsActual"], epsEstimate=r.get("epsEstimate")))
        elif r.get("scheduled_at"):
            if instant(r["scheduled_at"]) <= at:
                rows.append(row)
        elif calendar_proxy:
            rows.append(row)
    return rows


def impacts_by_day(cfg, calendar, ids, data, cutoff, calendar_proxy=False):
    news = sorted(data["news"], key=lambda n: n["datetime"])
    times = [n["datetime"] for n in news]
    impacts = {}
    for ts in calendar:
        d = ts.date()
        at = datetime.combine(d, cutoff, TZ)
        start = bisect_left(times, at.timestamp() - cfg["lookback_hours"] * 3600)
        end = bisect_right(times, at.timestamp())
        rows = visible_releases(data["earnings"], at, calendar_proxy)
        effects = evaluate(cfg, {"財報": rows, "公司": news[start:end]}, ids, at)
        if effects:
            impacts[d] = effects
    return impacts


def event_plans(planner, base, impacts, types):
    """只重算事件日，但從原分開始重排所有股票的名單、族群、進出場與資金分配。"""
    plans = base.copy()
    for d, stocks in impacts.items():
        active = {sid: [e for e in events if e["type"] in types] for sid, events in stocks.items()}
        if any(active.values()):
            plans[d] = planner.day(d, active)
    return plans


def signals(plans, calendar):
    return {(ts.date(), c.stock_id, h) for ts in calendar for c in plans[ts.date()].candidates for h in c.horizons}


def compare(ctx, settings, plans, base, calendar, stress=None):
    metrics, result = replay(ctx, plans, settings, {}, calendar, stress)
    before, after = signals(base, calendar), signals(plans, calendar)
    metrics.update(signals=len(after), added=len(after - before), removed=len(before - after),
                   ranking_changes=sum(
                       [c.stock_id for c in plans[t.date()].candidates] != [c.stock_id for c in base[t.date()].candidates]
                       for t in calendar))
    return metrics, result


def counts(impacts):
    unique = {(e["symbol"], e["type"], e.get("time", e.get("date")))
              for rows in impacts.values() for events in rows.values() for e in events}
    return dict(Counter(kind for _, kind, _ in unique))


def study(ctx, settings, data, config, base=None, planner=None):
    cutoff = time.fromisoformat(config["cutoff"])
    split = config["split"]
    cal = ctx.calendar
    windows = {"前段": cal[cal < split], "後段": cal[cal >= split], "全年": cal}
    if min(map(len, windows.values())) < 2:
        raise ValueError("前段與後段均須有可交易資料")
    if planner is None:
        planner = Planner(settings, ctx.frames, ctx.groups, ctx.series, ctx.shares)
    if base is None:
        base = {ts.date(): planner.day(ts.date()) for ts in cal}
    events = {proxy: impacts_by_day(settings.scoring["finnhub"], cal, set(ctx.frames), data, cutoff, proxy)
              for proxy in (False, True)}
    output = {"stocks": len(ctx.frames), "days": len(cal), "events": counts(events[False]),
              "days_with_events": len(events[False]), "with_proxy": counts(events[True]),
              "news_count": len(data["news"]), "earnings_count": len(data["earnings"]), "cases": {}}
    for label, variant in config["variants"].items():
        overrides = {f"scoring.finnhub.{k}": str(v) for k, v in variant.get("weights", {}).items()}
        s = apply_overrides(settings, overrides)
        planner.retarget(s)
        plans = event_plans(planner, base, events[variant.get("proxy", False)], variant["types"])
        metrics = {}
        for name, calendar in windows.items():
            m, result = compare(ctx, s, plans, base, calendar)
            metrics[name] = {**m, "records": result["trades"], "open": result["open_positions"],
                             "equity": [(d.isoformat(), round(v, 2)) for d, v in result["equity"]]}
        m, _ = compare(ctx, s, plans, base, cal, config["stress_slippage"])
        metrics["高滑價"] = m
        output["cases"][label] = metrics
    return output


def main():
    import yaml

    from engine.db import connect
    from engine.repository import Repository

    parser = argparse.ArgumentParser(description="以本機歷史快照進行唯讀事件對照")
    parser.add_argument("archive", type=Path)
    parser.add_argument("config", type=Path)
    args = parser.parse_args()
    opener = gzip.open if args.archive.suffix == ".gz" else open
    with opener(args.archive, "rt", encoding="utf-8") as file:
        data = json.load(file)
    config = yaml.safe_load(args.config.read_text())
    s = load_settings("free")
    with connect() as conn:
        conn.read_only = True
        ctx = load_context(s, Repository(conn), date.fromisoformat(config["start"]), date.fromisoformat(config["end"]))
    output = study(ctx, s, data, config)
    report = Path("reports/finnhub.json")
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(json.dumps(output, ensure_ascii=False, indent=2))
    print(report)


if __name__ == "__main__":
    main()
