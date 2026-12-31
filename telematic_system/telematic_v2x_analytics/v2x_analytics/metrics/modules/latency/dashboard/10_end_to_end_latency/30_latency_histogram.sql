-- title: Latency histogram | type: barchart | unit: percent | w: 24 | h: 8
-- Share of messages in each latency bin over the selected time range (sums to 100 %).
--   range  0 to the 99.5th percentile of latency; slower messages are counted in the last bin,
--          so rare outliers don't stretch the axis. Negative latencies (sender clock ahead of
--          the receiver) are counted in the first bin.
--   bin    2 % of the message rate (messages per second over the range) in ms, at least 2 ms,
--          rounded down to 1 / 2 / 5 x 10^n: a 10 Hz stream gets 2 ms bins, ~500 msg/s 10 ms;
--          and at least range / 500, so there are never more than about 500 bins
-- One pass over the table: messages are first counted in 1 ms bins (a few thousand rows at
-- most), and the percentiles, rate and final bins come from those counts; fast on busy feeds.
-- Every bin from 0 is returned so the axis starts at 0; empty bins are NULL (no bar).
WITH per_ms AS (
  SELECT floor(latency_e2e_ms)                                           AS latency,
         count(*)                                                        AS n,
         min(time)                                                       AS first_time,
         max(time)                                                       AS last_time
  FROM latency
  WHERE $filters
  GROUP BY 1
),
cumulative AS (
  SELECT latency, n, first_time, last_time,
         sum(n) OVER (ORDER BY latency ROWS UNBOUNDED PRECEDING)         AS n_up_to,
         sum(n) OVER ()                                                  AS total
  FROM per_ms
),
totals AS (
  SELECT max(total)                                                      AS total,
         CAST(to_unixtime(max(last_time)) - to_unixtime(min(first_time)) AS DOUBLE) AS span_s,
         greatest(min(CASE WHEN n_up_to >= 0.995 * total THEN latency END), 0)      AS range_end
  FROM cumulative
),
exact_bin AS (
  SELECT range_end,
         greatest(2.0, range_end / 500, coalesce(0.02 * total / nullif(span_s, 0), 2.0)) AS width
  FROM totals
),
round_bin AS (
  SELECT range_end,
         CASE WHEN width >= 5 * power(10.0, floor(log10(width))) THEN 5 * power(10.0, floor(log10(width)))
              WHEN width >= 2 * power(10.0, floor(log10(width))) THEN 2 * power(10.0, floor(log10(width)))
              ELSE power(10.0, floor(log10(width))) END                  AS width
  FROM exact_bin
),
binned AS (
  SELECT greatest(least(floor(per_ms.latency / bin.width) * bin.width, floor(bin.range_end / bin.width) * bin.width),
                  0.0)                                                   AS latency_ms,
         sum(per_ms.n)                                                   AS n
  FROM per_ms CROSS JOIN round_bin AS bin
  GROUP BY 1
),
binned_total AS (
  SELECT sum(n) AS total FROM binned
),
axis AS (
  SELECT unnest(range(0, CAST(floor(range_end / width) AS BIGINT) + 1)) * width AS latency_ms FROM round_bin
)
SELECT
  axis.latency_ms                                           AS latency_ms,
  100.0 * binned.n / binned_total.total                     AS pct_of_messages
FROM axis CROSS JOIN binned_total LEFT JOIN binned ON binned.latency_ms = axis.latency_ms
ORDER BY 1
