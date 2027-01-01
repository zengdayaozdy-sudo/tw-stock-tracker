import { saveNotify } from "@/app/actions";
import { ActionForm } from "@/components/ActionForm";
import { Panel } from "@/components/ui";
import { money, pct, timeTaipei } from "@/lib/format";
import { runtimeConfig, setting, settingsUpdated, totalCapital } from "@/lib/queries";
import { requireSession } from "@/lib/session";

export default async function SettingsPage() {
  await requireSession();
  const [{ config, synced }, capital, notify, setUpd] = await Promise.all([
    runtimeConfig(),
    totalCapital(),
    setting<Record<string, boolean>>("notify", {}),
    settingsUpdated(["notify"]),
  ]);
  const modified = (k: string) => (setUpd[k] ? `${timeTaipei(setUpd[k])} 修改` : "尚未修改");
  const prefs = { daily_report: true, intraday_stop_loss: true, system_alerts: true, ...notify };
  const pos = config.risk.position;

  return (
    <>
      <h1>設定</h1>
      <p className="sub">總資金依目前持股成本自動計算，影響建議張數；追蹤範圍由 PLAN 設定</p>

      <div className="grid two">
        <Panel icon="coins" title="總資金" meta="依持股自動計算">
          <div className="panel-body">
            <p className="num" style={{ fontSize: 22, margin: "0 0 6px" }}>{money(Number(capital))} 元</p>
            <p className="small muted">
              目前持股成本合計（含手續費），登錄買賣後自動更新；持股全部賣出時沿用最後一次的金額。單筆最大虧損 {pct(pos.risk_per_trade, 1, false)}、單檔上限 {pct(pos.max_position_pct, 0, false)}、
              單一族群上限 {pct(pos.max_group_pct, 0, false)}、最多 {pos.max_holdings} 檔（config/risk.yaml）
            </p>
          </div>
        </Panel>

        <Panel icon="bell" title="LINE 通知" meta={modified("notify")}>
          <div className="panel-body">
            <ActionForm action={saveNotify} submit="儲存" className="">
              {(
                [
                  ["daily_report", "每日報告（收盤後）"],
                  ["intraday_stop_loss", "盤中停損提醒"],
                  ["system_alerts", "系統警告"],
                ] as const
              ).map(([key, label]) => (
                <label key={key} style={{ display: "flex", gap: 8, alignItems: "center", marginBottom: 6 }}>
                  <input type="checkbox" name={key} defaultChecked={prefs[key]} />
                  {label}
                </label>
              ))}
            </ActionForm>
          </div>
        </Panel>
      </div>

      <div style={{ height: 14 }} />
      <Panel
        icon="layersLock"
        title={`追蹤模式 · ${config.plan_label}`}
        meta={synced ? `設定同步於 ${timeTaipei(config.updated_at)}` : "尚未同步（每日排程執行後更新）"}
      >
        {Object.keys(config.features).length ? (
          <table>
            <tbody>
              {Object.entries(config.features).map(([key, f]) => (
                <tr key={key}>
                  <td>{f.enabled ? f.label : <span className="lock">{f.label}</span>}</td>
                  <td>{f.enabled ? <span className="tag ok">已啟用</span> : <span className="faint small">{f.hint ?? "切換至全市場模式後可用"}</span>}</td>
                </tr>
              ))}
            </tbody>
          </table>
        ) : (
          <p className="empty">每日排程同步設定後顯示各功能狀態</p>
        )}
        <p className="panel-body small muted">
          行情與財報取自公開資料。自選股模式另含持股，全市場模式的歷史回補需要較長時間。
        </p>
      </Panel>
    </>
  );
}
