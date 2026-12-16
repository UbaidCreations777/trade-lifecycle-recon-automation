-- FO vs BO trade reconciliation in plain SQL (SQLite 3.39+ / any ANSI engine with FULL OUTER JOIN).
-- Same rules and tolerances as the Python engine; used as an independent cross-check.
-- Tolerances are bound as parameters: :px_abs, :px_rel, :amt_abs, :amt_rel

WITH bo_dedup AS (                       -- keep the first booking per reference
    SELECT * FROM bo WHERE rowid IN (SELECT MIN(rowid) FROM bo GROUP BY ref)
)
SELECT COALESCE(f.ref, b.ref) AS ref,
       CASE
         WHEN b.ref IS NULL                                               THEN 'MISSING_IN_BO'
         WHEN f.ref IS NULL                                               THEN 'MISSING_IN_FO'
         WHEN f.side <> b.side                                            THEN 'SIDE_MISMATCH'
         WHEN f.isin <> b.isin                                            THEN 'ISIN_MISMATCH'
         WHEN f.qty  <> b.qty                                             THEN 'QTY_MISMATCH'
         WHEN ABS(f.price - b.price) > MAX(:px_abs, :px_rel * ABS(f.price)) + 1e-9
                                                                          THEN 'PRICE_MISMATCH'
         WHEN f.settle_date <> b.settle_date                              THEN 'SETTLE_DATE_MISMATCH'
         WHEN f.trade_date  <> b.trade_date                               THEN 'TRADE_DATE_MISMATCH'
         WHEN f.cpty <> b.cpty                                            THEN 'CPTY_MISMATCH'
         WHEN f.ccy  <> b.ccy                                             THEN 'CCY_MISMATCH'
         WHEN ABS(f.net_amount - b.net_amount) > MAX(:amt_abs, :amt_rel * ABS(f.net_amount)) + 1e-9
                                                                          THEN 'AMOUNT_MISMATCH'
         ELSE 'MATCHED'
       END AS recon_status
FROM fo f
FULL OUTER JOIN bo_dedup b ON f.ref = b.ref

UNION ALL

SELECT ref, 'DUPLICATE'                  -- one row per extra booking
FROM bo GROUP BY ref HAVING COUNT(*) > 1;
