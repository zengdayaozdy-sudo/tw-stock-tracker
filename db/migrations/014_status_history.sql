-- 各交易日、交易所和類別獨立記錄。空陣列代表已確認當天沒有受限的普通股。
CREATE TABLE IF NOT EXISTS trading_status_history (
    date date NOT NULL,
    market text NOT NULL CHECK (market IN ('twse', 'tpex')),
    kind text NOT NULL CHECK (kind IN ('attention', 'disposition', 'full_delivery')),
    stock_ids text[] NOT NULL CHECK (array_position(stock_ids, NULL) IS NULL),
    blocks_entry boolean NOT NULL DEFAULT true,
    PRIMARY KEY (date, market, kind)
);

-- 保留原始訊號、每日計畫與作業紀錄。查詢時統一採用已確認的交易限制。
CREATE OR REPLACE VIEW entry_restrictions AS
    SELECT h.date, u.stock_id, h.kind
    FROM trading_status_history h CROSS JOIN LATERAL unnest(h.stock_ids) AS u(stock_id)
    WHERE h.blocks_entry;

CREATE OR REPLACE VIEW eligible_signals AS
    SELECT s.* FROM signals s
    WHERE s.side <> 'buy' OR NOT EXISTS (
        SELECT 1 FROM trading_status_history h
        WHERE h.date=s.date AND h.blocks_entry AND s.stock_id=ANY(h.stock_ids)
    );

-- 只更新有當日來源的交易狀態。保留成交量、新聞、事件等其他排雷原因。
CREATE OR REPLACE VIEW verified_screen_flags AS
    SELECT f.* FROM screen_flags f
    WHERE NOT EXISTS (
        SELECT 1 FROM trading_status_history h JOIN stocks s ON s.market=h.market
        WHERE f.filter='liquidity' AND h.date=f.date AND h.kind=f.detail->>'status'
          AND s.stock_id=f.stock_id
    )
    UNION ALL
    SELECT r.stock_id, r.date, 'liquidity'::text, 'exclude'::text,
           CASE r.kind WHEN 'attention' THEN '注意股' WHEN 'disposition' THEN '處置股' ELSE '全額交割股' END,
           jsonb_build_object('status',r.kind)
    FROM entry_restrictions r
    WHERE EXISTS (SELECT 1 FROM scores s WHERE s.date=r.date AND s.stock_id=r.stock_id)
       OR EXISTS (SELECT 1 FROM watchlist w WHERE w.stock_id=r.stock_id)
       OR EXISTS (SELECT 1 FROM screen_flags f WHERE f.date=r.date AND f.stock_id=r.stock_id);

CREATE OR REPLACE FUNCTION eligible_items(d date, items jsonb) RETURNS jsonb
LANGUAGE sql STABLE STRICT AS $$
    SELECT coalesce(jsonb_agg(e.item ORDER BY e.seq), '[]'::jsonb)
    FROM jsonb_array_elements(items) WITH ORDINALITY e(item,seq)
    WHERE NOT EXISTS (
        SELECT 1 FROM trading_status_history h
        WHERE h.date=d AND h.blocks_entry AND (e.item->>'stock_id')=ANY(h.stock_ids)
    )
$$;

CREATE OR REPLACE VIEW verified_daily_summaries AS
    SELECT date, facts, reasons,
           CASE WHEN jsonb_typeof(plan->'entries')='array'
                THEN jsonb_set(plan, '{entries}', eligible_items(date,plan->'entries'))
                ELSE plan END AS plan,
           narrative, generated_by, updated_at
    FROM daily_summaries;

-- 排程畫面保留實際的執行紀錄，個股觀察清單則隨公告修正。
CREATE OR REPLACE VIEW verified_jobs AS
    SELECT log_id, job, run_date, status,
           CASE WHEN job='signals' AND run_date IS NOT NULL THEN detail
             || CASE WHEN jsonb_typeof(detail->'setups')='array'
                     THEN jsonb_build_object('setups',eligible_items(run_date,detail->'setups')) ELSE '{}'::jsonb END
             || CASE WHEN jsonb_typeof(detail->'blocked')='array'
                     THEN jsonb_build_object('blocked',eligible_items(run_date,detail->'blocked')) ELSE '{}'::jsonb END
           ELSE detail END AS detail, started_at, finished_at
    FROM job_logs;
