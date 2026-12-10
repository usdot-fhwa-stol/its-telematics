-- title: Latency over time | type: timeseries | unit: ms | w: 19
-- End-to-end latency (message timestamp -> receipt): median and P99 per window.
-- Window = $__interval_ms, but at least 1 minute: a 10 Hz stream then has ~600 messages per
-- window, so P99 is a real 99th percentile; in shorter windows it collapses onto the median.
-- InfluxDB 3 can't multiply an INTERVAL by a number, so the interval is built as text and cast.
-- Windows with no messages are NULL (date_bin_gapfill), so the line breaks at outages.
SELECT
  date_bin_gapfill(CAST(concat(greatest($__interval_ms, 60000), ' milliseconds') AS INTERVAL), time) AS time,
  approx_percentile_cont(latency_e2e_ms, 0.5)               AS median,
  approx_percentile_cont(latency_e2e_ms, 0.99)              AS p99
FROM latency
WHERE $filters
GROUP BY 1
ORDER BY 1
