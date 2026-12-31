-- title: Latency stats | type: stats | unit: ms | w: 5
-- One row per statistic over the selected time range.
-- jitter = mean |latency(i) - latency(i-1)| over consecutive messages (latency_delta_ms).
WITH s AS (
  SELECT
    avg(latency_e2e_ms)                             AS mean,
    stddev(latency_e2e_ms)                          AS std,
    approx_percentile_cont(latency_e2e_ms, 0.50)    AS median,
    approx_percentile_cont(latency_e2e_ms, 0.99)    AS p99,
    avg(latency_delta_ms)                           AS jitter
  FROM latency
  WHERE $filters
)
SELECT 'Mean'   AS stat, mean   AS value, 1 AS ord FROM s
UNION ALL SELECT 'Std dev', std,    2 FROM s
UNION ALL SELECT 'Median',  median, 3 FROM s
UNION ALL SELECT 'P99',     p99,    4 FROM s
UNION ALL SELECT 'Jitter',  jitter, 5 FROM s
ORDER BY ord
