import { Suspense } from "react";
import { earningsCalendar, finnhubConfigured, marketNews } from "@/lib/finnhub";
import { num, shortDate, timeTaipei } from "@/lib/format";
import { Panel } from "./ui";

async function News() {
  const result = await marketNews(undefined, 5);
  if (!result.ok) return <p className="empty">{result.error}</p>;
  if (!result.data.length) return <p className="empty">目前沒有市場新聞</p>;
  return (
    <ul className="news">
      {result.data.map((item) => (
        <li key={item.url}>
          <a href={item.url} target="_blank" rel="noopener noreferrer">{item.headline}</a>
          <div className="small muted">
            {item.source} · <time dateTime={item.published_at}>{timeTaipei(item.published_at)}</time>
          </div>
        </li>
      ))}
    </ul>
  );
}

async function Earnings() {
  const result = await earningsCalendar();
  if (!result.ok) return <p className="empty">{result.error}</p>;
  if (!result.data.length) return <p className="empty">未來 7 天暫無財報公告</p>;
  return (
    <div className="table-wrap" style={{ maxHeight: 420, overflowY: "auto" }}>
      <table>
        <thead>
          <tr><th>日期</th><th>公司／代號</th><th>時段</th><th className="n">預估每股盈餘</th><th className="n">實際每股盈餘</th></tr>
        </thead>
        <tbody>
          {result.data.map((item, index) => (
            <tr key={index}>
              <td>{shortDate(item.date)}</td>
              <td className="num">{item.label}</td>
              <td>{item.session}</td>
              <td className="n">{num(item.epsEstimate, 2)}</td>
              <td className="n">{num(item.epsActual, 2)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export function FinnhubPanels() {
  if (!finnhubConfigured()) return null;
  return (
    <>
      <div className="gap" />
      <div className="grid two">
        <Panel icon="bell" title="國際市場新聞" meta="Finnhub · 機器翻譯 · 台灣時間">
          <Suspense fallback={<p className="empty">讀取新聞中…</p>}><News /></Suspense>
        </Panel>
        <Panel icon="calendar" title="美股財報行事曆" meta="Finnhub · 美東日期 · 含今天 7 天">
          <Suspense fallback={<p className="empty">讀取財報日程中…</p>}><Earnings /></Suspense>
        </Panel>
      </div>
    </>
  );
}
