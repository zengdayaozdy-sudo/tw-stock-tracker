import { Panel } from "@/components/ui";
import { pct } from "@/lib/format";
import { exceededLimit, weeklyReport, weeklyRules, type WeeklyReport } from "@/lib/weekly-research";
import styles from "./weekly.module.css";

function Rule({ report, rule }: { report: WeeklyReport; rule: WeeklyReport["baseline"] }) {
  const risk = [rule.metrics, rule.stress].some((m) => m.max_drawdown < report.max_drawdown);
  const annualRisk = exceededLimit(report, rule.trial);
  return (
    <div>
      <div className={styles.heading}>
        <h3>{rule.trial === 0 ? "現行規則" : `候選 #${rule.trial}`}</h3>
        <span className="small muted">單檔上限 {pct(rule.limit, 1, false)}</span>
        {risk ? <span className="tag warn">回撤超標</span> :
          annualRisk ? <span className="tag warn">一年期回撤超標</span> : null}
      </div>
      <div className="table-wrap">
        <table aria-label={rule.trial === 0 ? "現行規則回測" : "候選規則回測"}>
          <thead><tr><th>滑價</th><th className="n">年化報酬</th><th className="n">最大回撤</th><th className="n">平倉</th></tr></thead>
          <tbody>
            {([["metrics", report.slippage], ["stress", report.stress_slippage]] as const).map(([key, slip]) => (
              <tr key={key}>
                <td className="num">{pct(slip, 2, false)}</td>
                <td className="n">{pct(rule[key].cagr, 2)}</td>
                <td className="n">{pct(rule[key].max_drawdown, 2)}</td>
                <td className="n">{rule[key].trades} 筆</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}

function Validation({ report }: { report: WeeklyReport }) {
  return (
    <details className={styles.details}>
      <summary>向前驗證與分季回撤</summary>
      {report.folds.length > 0 && (
        <>
          <p className={styles.note}>每段開始前重新選參數，兩組從現金起算。下表列出該段報酬與最大回撤。無合格組時沿用現行規則。</p>
          <div className="table-wrap">
            <table aria-label="向前驗證">
              <thead><tr><th>驗證區間</th><th className="n">現行規則</th><th className="n">該段入選</th></tr></thead>
              <tbody>
                {report.folds.map((f) => (
                  <tr key={f.start}>
                    <td className="num small">{f.start}<br />{f.end}</td>
                    <td className="n">{pct(f.baseline.total_return, 2)}<br /><span className="small muted">回撤 {pct(f.baseline.max_drawdown, 2)}</span></td>
                    <td className="n">
                      {f.winner == null ? "無合格組" : f.winner === 0 ? "同現行" : (
                        <><span className="small muted">#{f.winner} </span>{pct(f.selected.total_return, 2)}<br />
                          <span className="small muted">回撤 {pct(f.selected.max_drawdown, 2)}</span></>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </>
      )}
      {report.stability.length > 0 && (
        <>
          <p className={styles.note}>每季從現金起算一年。各期重疊，超標期數按最大回撤計算。</p>
          <div className="table-wrap">
            <table aria-label="分季起算的一年期風險">
              <thead><tr><th>規則與滑價</th><th className="n">最低報酬</th><th className="n">最深回撤</th><th className="n">超標期數</th></tr></thead>
              <tbody>
                {report.stability.map((r) => (
                  <tr key={`${r.trial}-${r.slippage}`}>
                    <td>{r.trial === 0 ? "現行" : `#${r.trial}`} <span className="num small muted">{pct(r.slippage, 2, false)}</span></td>
                    <td className="n">{pct(r.lowest_return, 2)}</td>
                    <td className="n">{pct(r.worst_drawdown, 2)}</td>
                    <td className="n">{r.breaches} / {r.periods}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </>
      )}
      <p className={styles.note}>回測限當前自選股，已計入手續費、證交稅與滑價。結果受選股和還原價影響，不保證未來表現。輸入指紋 <span className="num">{report.fingerprint}</span></p>
    </details>
  );
}

export function WeeklyResearch({ entry, today }: {
  entry?: { run_date: string; status: string; detail: unknown }; today: string;
}) {
  const report = entry?.status === "success" ? weeklyReport(entry.detail) : null;
  const stale = entry && Date.parse(today) - Date.parse(entry.run_date) > 10 * 86400000;
  return (
    <Panel icon="chart" title="每週回測" meta={entry ? `${entry.run_date} 執行` : "每週維護後執行"}>
      {!report ? <p className="empty">{entry ? "本次摘要無法讀取，請查看回測紀錄。" : "首次回測完成後，這裡會顯示現行規則與候選組的報酬和回撤。"}</p> : (
        <div className={styles.research}>
          <div className={styles.intro}>
            {stale && <span className="tag warn">超過 10 天未更新</span>}
            <span className="num">{report.start} ～ {report.end}</span>
            <span>{report.universe} 檔 · {report.days} 個交易日 · 最多持有 {report.max_holdings} 檔</span>
          </div>
          <p className={styles.explanation}>
            {report.trials} 組中有 {report.passed} 組在兩種滑價下都符合最大回撤不超過 {pct(-report.max_drawdown, 1, false)}、平倉至少 {report.min_trades} 筆。
            {!report.candidate ? "本週沒有候選組。" : report.candidate.trial === 0 ? "現行規則在合格組中年化報酬最高。" : "候選組按一般滑價的年化報酬排序。"}
            僅供研究，未自動調整交易設定。
          </p>
          <div className={styles.rules}>
            {weeklyRules(report).map((rule) => <Rule key={rule.trial} report={report} rule={rule} />)}
          </div>
          <Validation report={report} />
        </div>
      )}
    </Panel>
  );
}
