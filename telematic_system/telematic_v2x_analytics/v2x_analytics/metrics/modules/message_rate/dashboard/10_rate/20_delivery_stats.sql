-- title: Delivery stats | type: stats | unit: none | w: 5 | h: 9
-- Over the selected time range. The table has a row per second with messages, so a silence is
-- the distance between two rows of a sender, less the second itself; counted from 2 s, because a
-- 1 Hz stream with jitter can skip a second without being late.
--   Avg rate        messages per second and sender while data was arriving (silences left out)
--   x nominal       with one message type selected: messages received / messages expected at
--                   the nominal rate (MAP, TIM and
--                   RTCM 1 Hz, the others 10 Hz) between each sender's first and last message,
--                   silences included. 1 = as expected; a sensor that sends each scan as
--                   several SDSMs reads above 1
--   Avg size        bytes per encoded J2735 message
--   Throughput      message bytes per second between the first and last message, as kbit/s
-- Values are text because each row has its own unit.
WITH r AS (
  SELECT time, source, msg_type, site, sender_id, messages, bytes,
         (CAST(time AS BIGINT) - lag(CAST(time AS BIGINT))
            OVER (PARTITION BY source, msg_type, site, sender_id ORDER BY time)) / 1e9 - 1 AS silence_s
  FROM message_rate
  WHERE $filters
),
p AS (
  SELECT msg_type, sum(messages) AS n, sum(bytes) AS b, min(time) AS t0, max(time) AS t1,
         (CAST(max(time) AS BIGINT) - CAST(min(time) AS BIGINT)) / 1e9 + 1 AS span_s,
         max(CASE WHEN msg_type IN ('MAP', 'TIM', 'RTCM') THEN 1.0 ELSE 10.0 END) AS nominal,
         count(CASE WHEN silence_s >= 2 THEN 1 END) AS silences,
         coalesce(sum(CASE WHEN silence_s >= 2 THEN silence_s END), 0) AS silent_s,
         coalesce(max(silence_s), 0) AS longest_s
  FROM r
  GROUP BY source, msg_type, site, sender_id
),
s AS (
  SELECT sum(n) AS n, sum(b) AS b, sum(span_s - silent_s) AS arriving_s, sum(nominal * span_s) AS expected,
         count(DISTINCT msg_type) AS types,
         (CAST(max(t1) AS BIGINT) - CAST(min(t0) AS BIGINT)) / 1e9 + 1 AS span_s,
         sum(silences) AS silences, max(longest_s) AS longest_s
  FROM p
)
SELECT 'Avg rate' AS stat, concat(CAST(round(n / nullif(arriving_s, 0), 2) AS VARCHAR), ' Hz') AS value, 1 AS ord FROM s
UNION ALL SELECT 'x nominal', CAST(round(n / expected, 2) AS VARCHAR), 2 FROM s WHERE types = 1
UNION ALL SELECT 'Messages', CAST(n AS VARCHAR), 3 FROM s
UNION ALL SELECT 'Avg size', concat(CAST(CAST(round(CAST(b AS DOUBLE) / n, 0) AS BIGINT) AS VARCHAR), ' bytes'), 4 FROM s
UNION ALL SELECT 'Throughput', concat(CAST(round(8.0 * b / span_s / 1000, 1) AS VARCHAR), ' kbit/s'), 5 FROM s
UNION ALL SELECT 'Silences (2 s or more)', CAST(silences AS VARCHAR), 6 FROM s
UNION ALL SELECT 'Longest silence', concat(CAST(CAST(round(longest_s, 0) AS BIGINT) AS VARCHAR), ' s'), 7 FROM s
ORDER BY ord
