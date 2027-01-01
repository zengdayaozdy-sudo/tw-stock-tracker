import Link from "next/link";
import { Icon, type IconName } from "./Icon";
import { HORIZON_LABELS, num, pct, timeTaipei, tone } from "@/lib/format";
import type { ScoreRow, Signal } from "@/lib/queries";

export function Panel({
  title,
  meta,
  icon,
  tone,
  children,
}: {
  title: string;
  meta?: React.ReactNode;
  icon?: IconName;
  tone?: "up" | "down" | "warn";
  children: React.ReactNode;
}) {
  return (
    <section className={`panel${tone ? ` panel-${tone}` : ""}`}>
      <div className="panel-head">
        <h2>
          {icon && (
            <span className="panel-icon">
              <Icon name={icon} />
            </span>
          )}
          {title}
        </h2>
        {meta && <span className="meta">{meta}</span>}
      </div>
      {children}
    </section>
  );
}

export function StockLink({ id, name }: { id: string; name?: string | null }) {
  return (
    <Link href={`/stocks/${id}`}>
      <span className="num">{id}</span> {name ?? ""}
    </Link>
  );
}

type Flag = { filter: string; kind: string; reason: string };
const KIND_CLASS: Record<string, string> = { exclude: "block", block: "block", warn: "warn" };

/** 盤勢消息套用到全部自選股，每列內容相同：表格只在上方列一次，列內不重複 */
const MARKET_PREFIX = "盤勢消息";
const isMarket = (text: string) => text.startsWith(MARKET_PREFIX);
const isGroupNews = (text: string) => text.startsWith("族群消息");

/** 同一則新聞會因分類不同（出口管制、國際財經…）各出一筆，以標題去重；回傳「類型：標題」 */
function dedupeMarket(texts: string[]): string[] {
  const seen = new Set<string>();
  const out: string[] = [];
  for (const t of texts) {
    const body = t.replace(/^盤勢消息(（[^）]*）)?：/, "");
    const title = body.split("：").slice(1).join("：") || body;
    if (seen.has(title)) continue;
    seen.add(title);
    out.push(body);
  }
  return out;
}

/** 盤勢消息摘要列：預設收合，點開看全部標題 */
export function MarketNewsNote({ items, scope = "全部自選股" }: { items: string[]; scope?: string }) {
  const list = dedupeMarket(items.filter(isMarket));
  if (!list.length) return null;
  return (
    <details className="market-note">
      <summary>
        <span className="tag warn">盤勢消息 {list.length} 則</span>
        <span className="small muted">適用{scope}，只警示不排除，各列不重複列出</span>
        <span className="market-note-toggle small">展開</span>
      </summary>
      <ul>
        {list.map((t) => {
          const [event, ...rest] = t.split("：");
          return (
            <li key={t}>
              <span className="faint">{rest.length ? event : "盤勢"}</span>
              <span>{rest.length ? rest.join("：") : t}</span>
            </li>
          );
        })}
      </ul>
    </details>
  );
}

const clip = (t: string, n = 22) => (t.length > n ? `${t.slice(0, n)}…` : t);

/** 標籤列：族群消息超過 1 則時收成一個可展開的標籤，避免一列長成一整面牆 */
function TagRow({ items, lead }: { items: { text: string; cls: string }[]; lead?: React.ReactNode }) {
  const group = items.filter((i) => isGroupNews(i.text));
  const rest = items.filter((i) => !isGroupNews(i.text));
  if (!rest.length && !group.length && !lead) return null;
  return (
    <span className="tags">
      {lead}
      {rest.map((i) => (
        <span key={i.text} className={`tag ${i.cls}`} title={i.text}>
          {clip(i.text, 28)}
        </span>
      ))}
      {group.length === 1 && (
        <span className="tag warn" title={group[0].text}>
          {clip(group[0].text, 28)}
        </span>
      )}
      {group.length > 1 && (
        <details className="tag-more">
          <summary className="tag warn">族群消息 ×{group.length}</summary>
          <ul>
            {group.map((g) => (
              <li key={g.text}>{g.text.replace(/^族群消息/, "")}</li>
            ))}
          </ul>
        </details>
      )}
    </span>
  );
}

export function FlagTags({ flags, hideMarket = false }: { flags?: Flag[]; hideMarket?: boolean }) {
  if (!flags?.length) return null;
  const market = flags.filter((f) => isMarket(f.reason));
  const items = flags
    .filter((f) => !isMarket(f.reason))
    .map((f) => ({ text: f.reason, cls: KIND_CLASS[f.kind] ?? "" }));
  const marketCount = dedupeMarket(market.map((f) => f.reason)).length;
  const lead =
    !hideMarket && marketCount ? (
      <span className="tag warn" title={dedupeMarket(market.map((f) => f.reason)).join("\n")}>
        盤勢消息 ×{marketCount}
      </span>
    ) : undefined;
  return <TagRow items={items} lead={lead} />;
}

export function Change({ value, digits = 1 }: { value: number | null | undefined; digits?: number }) {
  return <span className={tone(value)}>{pct(value, digits)}</span>;
}

export function lotsText(s: Signal): string {
  if (s.suggested_lots) return `${s.suggested_lots} 張`;
  const odd = s.detail?.sizing?.odd_shares;
  return odd ? `零股 ${odd} 股` : "0 張";
}

export function BuySignalTable({ signals, showDate = false }: { signals: Signal[]; showDate?: boolean }) {
  if (!signals.length) return <p className="empty">沒有買進訊號</p>;
  const marketAll = signals.flatMap((s) => (s.detail?.warnings ?? []).filter(isMarket));
  return (
    <>
    <MarketNewsNote items={marketAll} scope="全部買進訊號" />
    <div className="table-wrap">
      <table>
        <thead>
          <tr>
            {showDate && <th>日期</th>}
            <th>股票</th>
            <th>週期</th>
            <th className="n">總分</th>
            <th className="n">基／技／籌</th>
            <th className="n">收盤</th>
            <th className="n">買進區間</th>
            <th className="n">停損</th>
            <th className="n">停利</th>
            <th className="n">建議</th>
            <th>觸發與提示</th>
          </tr>
        </thead>
        <tbody>
          {signals.map((s) => {
            const sc = s.detail?.score ?? {};
            return (
              <tr key={`${s.date}-${s.stock_id}-${s.horizon}`}>
                {showDate && <td className="num">{s.date}</td>}
                <td>
                  <StockLink id={s.stock_id} name={s.detail?.name} />
                </td>
                <td>{HORIZON_LABELS[s.horizon]}</td>
                <td className="n">{num(sc.total, 1)}</td>
                <td className="n">
                  {num(sc.fundamental, 0)}／{num(sc.technical, 0)}／{num(sc.chips, 0)}
                </td>
                <td className="n">{num(s.detail?.close)}</td>
                <td className="n">
                  {num(s.entry_low)}–{num(s.entry_high)}
                </td>
                <td className="n down">{num(s.stop_loss)}</td>
                <td className="n up">{num(s.take_profit)}</td>
                <td className="n">{lotsText(s)}</td>
                <td className="notes">
                  <div className="clip" title={(s.detail?.trigger_text ?? []).join("、")}>
                    {(s.detail?.trigger_text ?? []).join("、")}
                  </div>
                  {s.detail?.high_score_reasons?.length ? (
                    <div className="clip small muted" title={s.detail.high_score_reasons.join("、")}>
                      高分理由：{s.detail.high_score_reasons.join("、")}
                    </div>
                  ) : null}
                  <TagRow
                    lead={
                      s.detail?.regime && s.detail.regime !== "normal" ? (
                        <span className="tag block">
                          {s.detail.regime_label} ×{s.detail.size_factor}
                        </span>
                      ) : undefined
                    }
                    items={[...(s.detail?.warnings ?? []), ...(s.detail?.sizing?.notes ?? [])]
                      .filter((w: string) => !isMarket(w))
                      .map((w: string) => ({ text: w, cls: "warn" }))}
                  />
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
    </>
  );
}

const DIM_LABELS: Record<string, string> = { fundamental: "基本面", technical: "技術面", chips: "籌碼面" };

type Indicator = {
  key: string;
  label: string;
  dimension: string;
  raw: number | null;
  score: number | null;
  locked?: boolean;
  weight: number;
  dimension_weight: number;
  contribution: number;
  self_percentile: number | null;
  peer_percentile: number | null;
  note: string | null;
};

export function ScoreBreakdown({ score }: { score: ScoreRow & { date?: string } }) {
  if (score.status === "insufficient_data")
    return <p className="empty">資料不足未評分：{score.breakdown?.reason ?? ""}</p>;
  const items: Indicator[] = score.breakdown?.indicators ?? [];
  const adjustment: {
    base: number; delta: number; observed: string; block: string[];
    events: { reason: string; points: number; url?: string; time?: number }[];
  } | undefined = score.breakdown?.finnhub;
  return (
    <div className="table-wrap">
      {adjustment && (
        <div className="panel-body">
          <strong>國際事件</strong> · 原分 {num(adjustment.base, 2)} 分
          <span className={tone(adjustment.delta)}> {adjustment.delta > 0 ? "+" : ""}{num(adjustment.delta, 2)} 分</span>
          <span> → {num(score.total, 2)} 分</span>
          <div className="small muted">資料截至台灣時間 {timeTaipei(adjustment.observed)}，合計依加減分上限調整。</div>
          {adjustment.events.map((event, i) => (
            <div className="small" key={i}>
              <span className={tone(event.points)}>{event.points > 0 ? "+" : ""}{event.points} 分</span> · {event.reason}
              {event.time && <> · {timeTaipei(new Date(event.time * 1000))}</>}
              {event.url?.startsWith("https://") && <> · <a href={event.url} target="_blank" rel="noopener noreferrer">新聞原文</a></>}
            </div>
          ))}
          {adjustment.block.length > 0 && <p className="small">暫緩買進，原因為{adjustment.block.join("、")}。</p>}
        </div>
      )}
      <table>
        <thead>
          <tr>
            <th>指標</th>
            <th className="n">原始值</th>
            <th className="n">自身</th>
            <th className="n">同族群</th>
            <th>分數</th>
            <th className="n">權重</th>
            <th className="n">貢獻</th>
            <th>備註</th>
          </tr>
        </thead>
        <tbody>
          {(["fundamental", "technical", "chips"] as const).map((dim) => [
            <tr key={dim}>
              <td colSpan={8}>
                <strong>{DIM_LABELS[dim]}</strong>{" "}
                <span className="num">{num(score[dim], 1)}</span>
                <span className="faint small"> × {pct(score.breakdown?.dimensions?.[dim]?.weight, 0, false)}</span>
              </td>
            </tr>,
            ...items
              .filter((i) => i.dimension === dim)
              .map((i) =>
                i.locked ? (
                  <tr key={i.key} className="locked-row">
                    <td>
                      <span className="lock">{i.label}</span>
                    </td>
                    <td colSpan={6} className="small faint">
                      未解鎖，不計分（權重已分給同面向其他指標）
                    </td>
                    <td className="small muted">{(i.note ?? "").replace(/^未解鎖：/, "")}</td>
                  </tr>
                ) : (
                <tr key={i.key}>
                  <td>{i.label}</td>
                  <td className="n">{i.raw === null ? "—" : num(i.raw, Math.abs(i.raw) < 10 ? 3 : 1)}</td>
                  <td className="n">{num(i.self_percentile, 0)}</td>
                  <td className="n">{num(i.peer_percentile, 0)}</td>
                  <td>
                    <span className="bar">
                      <span style={{ width: `${Math.max(0, Math.min(100, i.score ?? 0))}%` }} />
                    </span>{" "}
                    <span className="num small">{num(i.score, 0)}</span>
                  </td>
                  <td className="n">{pct(i.weight, 0, false)}</td>
                  <td className="n">{num(i.contribution, 1)}</td>
                  <td className="small muted">{i.note ?? ""}</td>
                </tr>
                ),
              ),
          ])}
        </tbody>
      </table>
    </div>
  );
}
