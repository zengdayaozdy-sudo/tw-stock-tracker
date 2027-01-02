import { Panel } from "@/components/ui";
import { timeTaipei, todayTaipei } from "@/lib/format";
import { jobsRecent, lastHeartbeat, latestJobAny, sourceCoverage } from "@/lib/queries";
import { requireSession } from "@/lib/session";
import { weeklyReport } from "@/lib/weekly-research";
import { WeeklyResearch } from "./WeeklyResearch";
import styles from "./coverage.module.css";

const JOB_LABELS: Record<string, string> = {
  fetch: "資料抓取", liquidity: "流動性", news: "消息面", score: "評分", filters: "濾網", signals: "買進訊號",
  holdings: "持股檢查", notify: "LINE 報告", alert: "系統警告", backfill: "歷史回補", intraday_alert: "盤中停損提醒",
  holders: "集保股權分散", weekly_research: "每週回測",
};
const STATUS_TAG: Record<string, string> = { success: "ok", failed: "block", skipped: "", running: "warn" };
const STATUS_LABELS: Record<string, string> = { success: "成功", failed: "失敗", skipped: "略過", running: "執行中" };

function summary(job: string, d: Record<string, any>): string { // eslint-disable-line @typescript-eslint/no-explicit-any
  if (d.error) return String(d.error).slice(0, 120);
  switch (job) {
    case "weekly_research": {
      const r = weeklyReport(d);
      return r ? `${r.days} 個交易日，${r.trials} 組中有 ${r.passed} 組通過兩種滑價測試` : "無法讀取摘要";
    }
    case "fetch":
      return d.counts ? `股價 ${d.counts.prices ?? 0}、財報 ${d.counts.financials ?? 0}、補入外資持股 ${d.counts.shareholding ?? 0} 筆` : "";
    case "holders":
      return `${d.date ?? ""} 更新 ${d.rows ?? 0} 檔`
        + (d.history_rows != null ? `，補入 ${d.history_rows} 筆歷史，待回補 ${d.pending_weeks} 週` : "")
        + (d.warnings?.length ? `，${d.warnings[0]}` : "");
    case "backfill":
      return d.counts ? `股價 ${d.counts.prices ?? 0}、財報 ${d.counts.financials ?? 0}，待回補 ${d.counts.pending ?? 0} 批`
        + (d.counts.warning_count ? `，${d.counts.warning_count} 項提示，${d.counts.warnings?.[0] ?? ""}` : "") : "";
    case "score":
      return `評分 ${d.scored ?? 0} 檔，資料不足 ${d.insufficient ?? 0}`;
    case "signals":
      return d.status === "halted" || d.status === "closed" ? String(d.reason) : `候選 ${d.candidates ?? 0}，訊號 ${d.signals ?? 0}`;
    case "filters":
      return d.light_label ? `燈號 ${d.light_label}，弱勢族群 ${(d.weak_groups ?? []).join("、") || "無"}` : "";
    case "news":
      return `收集 ${d.collected ?? 0}、判讀 ${d.judged ?? 0}、排除 ${d.excluded ?? 0}`;
    case "notify":
      return d.report_sent ? "報告已送出" : d.report_skipped ?? (d.line_configured === false ? "未設定 LINE" : "");
    default:
      return d.reason ? String(d.reason) : "";
  }
}

export default async function StatusPage() {
  await requireSession();
  const today = todayTaipei();
  const [jobs, coverage, heartbeat, fetchToday, research] = await Promise.all([
    jobsRecent(14),
    sourceCoverage(),
    lastHeartbeat("monitor_heartbeat"),
    latestJobAny("fetch"),
    latestJobAny("weekly_research"),
  ]);
  const quality = fetchToday?.detail?.quality;

  return (
    <>
      <h1>系統狀態</h1>
      <p className="sub">檢查自選股與持股的資料涵蓋率、行情日期和最近 14 天排程紀錄</p>

      <div className="grid two">
        <Panel icon="checkCircle" title="最近一次資料完整性" meta={fetchToday?.run_date ?? today}>
          <div className="panel-body">
            {!fetchToday ? (
              <span className="tag warn">尚未抓取</span>
            ) : fetchToday.status === "skipped" ? (
              <span className="tag">{fetchToday.detail?.reason ?? "略過"}</span>
            ) : quality ? (
              <>
                <span className={`tag ${quality.ok ? "ok" : "block"}`}>{quality.ok ? "通過" : "未通過，已暫停訊號"}</span>
                <ul className="small">
                  {(quality.errors ?? []).map((e: string) => <li key={e} className="up">{e}</li>)}
                  {(quality.warnings ?? []).slice(0, 15).map((w: string) => <li key={w} className="muted">{w}</li>)}
                </ul>
              </>
            ) : (
              <span className="tag">{STATUS_LABELS[fetchToday.status] ?? fetchToday.status}</span>
            )}
          </div>
        </Panel>

        <Panel icon="radar" title="盤中停損監控">
          <div className="panel-body">
            {heartbeat ? <>最後心跳 <span className="num">{timeTaipei(heartbeat)}</span></> : "尚未啟動（在 Mac 上執行 deploy/launchd/install.sh）"}
          </div>
        </Panel>
      </div>

      <div style={{ height: 14 }} />
      <div className="grid two">
        <Panel icon="database" title="自選股與持股" meta="依各資料更新週期">
          <div className={`table-wrap ${styles.coverage}`}>
            <table>
              <thead><tr><th>資料</th><th>日期或期別</th><th className="n">涵蓋檔數</th></tr></thead>
              <tbody>
                {coverage.stocks.map((s) => (
                  <tr key={s.name}>
                    <td>{s.name}</td>
                    <td className="num small">{s.period ?? "—"}</td>
                    <td className="n">
                      {s.total ? <span className={`tag ${s.available === s.total ? "ok" : "warn"}`}>{s.available} / {s.total}</span> : "—"}
                    </td>
                  </tr>
                ))}
                {coverage.ownership.map((s) => (
                  <tr key={s.name}>
                    <td>{s.name}</td>
                    <td className="num small">{s.period ?? "尚無資料"}</td>
                    <td className="n">
                      {s.total ? <span className={`tag${s.available < s.total ? " warn" : ""}`}>{s.available} / {s.total}</span> : "—"}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <div className={`panel-body small muted ${styles.notes}`}>
            {(coverage.pledge.twse || coverage.pledge.tpex) && (
              <p className={styles.dates}>
                <strong>質押出表日</strong>
                {coverage.pledge.twse && <span>上市 {coverage.pledge.twse}</span>}
                {coverage.pledge.tpex && <span>上櫃 {coverage.pledge.tpex}</span>}
              </p>
            )}
            <p className={styles.dates}>
              <strong>公開資訊觀測站法說會</strong>
              {coverage.conferences.next
                ? <><span>至 {coverage.conferences.through} 共 {coverage.conferences.companies} 檔</span>
                    <span>最近一場 {coverage.conferences.next}</span></>
                : <span>至 {coverage.conferences.through} 尚無自動匯入的場次</span>}
            </p>
            <p>董監質押比按月統計，從各市場出表日開始計分。集保採週檔資料日，下一個交易日才計分。</p>
            <p>行情核對開高低收、成交量與金額。零股日報包含明列零成交的股票。估值核對股價淨值比及殖利率。停牌、未公告或不適用信用交易時可能缺值。</p>
          </div>
        </Panel>
        <Panel icon="database" title="市場指標" meta="美股採紐約交易日">
          <div className={`table-wrap ${styles.coverage}`}>
            <table>
              <thead><tr><th>指標</th><th>主要來源</th><th className="n">最新日期</th></tr></thead>
              <tbody>
                {coverage.markets.map((m) => (
                  <tr key={m.name}>
                    <td>{m.name}</td>
                    <td className="small muted">{m.primary}</td>
                    <td className="n num small">{m.date ?? "尚無資料"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <p className="panel-body small muted">台股燈號使用前一個美股交易日的收盤價。歷史缺口優先保留原有數值。</p>
        </Panel>
      </div>

      <div style={{ height: 14 }} />
      <WeeklyResearch entry={research} today={today} />
      <div style={{ height: 14 }} />
      <Panel icon="list" title="排程紀錄" meta={`${jobs.length} 筆`}>
        <div className="table-wrap">
          <table>
            <thead>
              <tr>
                <th>開始</th>
                <th>步驟</th>
                <th>資料日</th>
                <th>結果</th>
                <th className="n">耗時</th>
                <th>摘要</th>
              </tr>
            </thead>
            <tbody>
              {jobs.map((j) => {
                const secs = j.finished_at ? (new Date(j.finished_at).getTime() - new Date(j.started_at).getTime()) / 1000 : null;
                return (
                  <tr key={j.log_id}>
                    <td className="num small">{timeTaipei(j.started_at)}</td>
                    <td>{JOB_LABELS[j.job] ?? j.job}</td>
                    <td className="num small">{j.run_date ?? "—"}</td>
                    <td><span className={`tag ${STATUS_TAG[j.status] ?? ""}`}>{STATUS_LABELS[j.status] ?? j.status}</span></td>
                    <td className="n">{secs === null ? "—" : secs < 60 ? `${secs.toFixed(0)} 秒` : `${(secs / 60).toFixed(1)} 分`}</td>
                    <td className="wrap small muted">{summary(j.job, j.detail ?? {})}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      </Panel>
    </>
  );
}
