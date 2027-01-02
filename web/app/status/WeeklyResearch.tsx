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

function Reference({ report }: { report: WeeklyReport }) {
  const ref = report.reference;
  if (!ref) return null;
  const high = ref.slips[ref.slips.length - 1];
  const risk = (v: number) => v < report.max_drawdown
    ? <span className={`tag warn ${styles.breach}`} title="超過回撤門檻">{pct(v, 2)}</span> : pct(v, 2);
  return (
    <details className={styles.details}>
      <summary>單檔上限與公告延遲測試</summary>
      <p className={styles.note}>
        現行組保持原設定。對照組用 {ref.entry_score} 分入選、{ref.exit_score} 分出場，移動停利回落 {pct(ref.trailing_percent, 0, false)}，
        {ref.breakeven_at == null ? "停用保本停損" : `保本門檻 ${pct(ref.breakeven_at, 0, false)}`}。只做風險比較，不參與排名。
      </p>
      <div className="table-wrap">
        <table aria-label="單檔上限與公告延遲測試">
          <thead><tr><th>單檔上限</th><th className="n">年化</th><th className="n">一般回撤</th><th className="n">延遲回撤</th></tr></thead>
          <tbody>
            {ref.rows.map((row) => (
              <tr key={`${row.baseline}-${row.limit}`}>
                <td>{row.baseline ? "現行" : "對照"} {pct(row.limit, 0, false)}</td>
                <td className="n">{pct(row.cagr, 2)}</td>
                <td className="n">{risk(row.max_drawdown)}</td>
                <td className="n">{risk(row.delayed_drawdown)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <p className={styles.note}>
        年化及一般回撤按每筆滑價 {pct(report.slippage, 2, false)} 計算。
        延遲回撤將月營收和季報延後 {ref.delay_days} 天，滑價提高到 {pct(high, 2, false)}。
        標色代表回撤超過 {pct(-report.max_drawdown, 1, false)}。
      </p>
      {ref.rows[0].periods > 0 && (
        <>
          <div className="table-wrap">
            <table aria-label="固定規則按季起算的一年期風險">
              <thead><tr><th>單檔上限</th><th className="n">最深回撤</th><th className="n">超標次數</th></tr></thead>
              <tbody>
                {ref.rows.map((row) => (
                  <tr key={`${row.baseline}-${row.limit}`}>
                    <td>{row.baseline ? "現行" : "對照"} {pct(row.limit, 0, false)}</td>
                    <td className="n">{row.rolling_worst == null ? "—" : risk(row.rolling_worst)}</td>
                    <td className="n">{row.breaches} / {row.periods}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <p className={styles.note}>
            依原公告日期，每季起算一年。{ref.rows[0].periods / ref.slips.length} 個重疊區段各測 {ref.slips.length} 種滑價，次數不代表未來發生機率。
          </p>
        </>
      )}
    </details>
  );
}

function OddLotAudit({ report }: { report: WeeklyReport }) {
  const ref = report.reference;
  const audit = ref?.odd_lots;
  if (!ref || !audit) return null;
  const base = audit.rows[0]?.standard;
  const missing = audit.rows.some((r) => r.standard.missing || r.delayed.missing);
  const risk = (v?: number) => v != null && v < report.max_drawdown
    ? <span className={`tag warn ${styles.breach}`} title="超過回撤門檻">{pct(v, 2)}</span> : pct(v, 2);
  return (
    <details className={styles.details}>
      <summary>盤中零股成交對照</summary>
      <p className={styles.explanation}>
        {audit.expected.toLocaleString("zh-TW")} 筆個股日行情中，有 {audit.available.toLocaleString("zh-TW")} 筆零股日報，
        其中 {audit.zero_volume.toLocaleString("zh-TW")} 筆零成交。
        {base?.metrics && <>現行組平倉 {base.metrics.trades} 筆，其中 {base.sold} 筆為零股。</>}
        {!audit.available && "取得零股日報後才會列出對照。"}
      </p>
      {!!audit.rows.length && (
        <>
          <div className="table-wrap">
            <table aria-label="一般行情與盤中零股成交對照">
              <thead>
                <tr><th>單檔上限</th><th className="n">原試算</th><th className="n">零股分流</th><th className="n">壓力回撤</th></tr>
              </thead>
              <tbody>
                {audit.rows.map((row, i) => {
                  const original = ref.rows[i];
                  const actual = row.standard.metrics;
                  return (
                    <tr key={`${i}-${row.limit}`}>
                      <td>{original.baseline ? "現行" : "對照"} {pct(row.limit, 0, false)}</td>
                      <td className="n">{pct(original.cagr, 2)}<br />{risk(original.max_drawdown)}</td>
                      <td className="n">{pct(actual?.cagr, 2)}<br />{risk(actual?.max_drawdown)}</td>
                      <td className="n">{risk(row.delayed.metrics?.max_drawdown)}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
          <p className={styles.note}>
            原試算和零股分流上排為年化報酬，下排為最大回撤。分流只替換零股的成交行情，保留原選股與收盤估值。
            壓力回撤另將財報和月營收延後 {ref.delay_days} 天，滑價提高到 {pct(Math.max(...ref.slips), 2, false)}。
            當日成交股數不足時不成交。日報無法還原排隊順序或部分成交。
            {missing && "破折號表示委託缺少當日零股行情，該次試算未列績效。"}
          </p>
        </>
      )}
    </details>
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
          <Reference report={report} />
          <OddLotAudit report={report} />
        </div>
      )}
    </Panel>
  );
}
