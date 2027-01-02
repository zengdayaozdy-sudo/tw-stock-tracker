-- 公開資訊觀測站 IRB180。月份和實際出表日分開保存，依出表日回放。
CREATE TABLE IF NOT EXISTS pledge_history (
    stock_id text NOT NULL REFERENCES stocks(stock_id),
    period date NOT NULL CHECK (extract(day FROM period) = 1),
    market text NOT NULL CHECK (market IN ('twse','tpex')),
    published_date date NOT NULL CHECK (published_date >= (period + interval '1 month')::date),
    ratio numeric(5,2) NOT NULL CHECK (ratio BETWEEN 0 AND 100),
    -- 轉上市當月，兩個市場可能都收錄相同公司，各自留存。
    PRIMARY KEY (stock_id, period, market),
    UNIQUE (stock_id, published_date, market)
);
CREATE INDEX IF NOT EXISTS pledge_history_period_idx ON pledge_history(period, market);
