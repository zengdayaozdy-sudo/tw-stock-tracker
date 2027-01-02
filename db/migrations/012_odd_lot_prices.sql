-- 盤中零股行情只供成交對照。無成交的報價列明確記為零量，缺檔則沒有該列。
CREATE TABLE IF NOT EXISTS odd_lot_prices (
    stock_id text NOT NULL REFERENCES stocks(stock_id),
    date date NOT NULL,
    open numeric,
    high numeric,
    low numeric,
    close numeric,
    volume bigint NOT NULL CHECK (volume >= 0),
    trades integer NOT NULL CHECK (trades >= 0),
    turnover bigint NOT NULL CHECK (turnover >= 0),
    PRIMARY KEY (stock_id, date),
    CHECK (
      (volume = 0 AND trades = 0 AND turnover = 0
       AND open IS NULL AND high IS NULL AND low IS NULL AND close IS NULL)
      OR
      (volume > 0 AND trades BETWEEN 1 AND volume AND volume <= trades::bigint * 999
       AND open IS NOT NULL AND high IS NOT NULL AND low IS NOT NULL AND close IS NOT NULL
       AND low > 0 AND open BETWEEN low AND high AND close BETWEEN low AND high
       AND turnover BETWEEN low * volume - trades AND high * volume + trades)
    )
);
CREATE INDEX IF NOT EXISTS odd_lot_prices_date_idx ON odd_lot_prices(date);
