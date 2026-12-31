-- title: Message rate over time | unit: hertz | w: 19 | h: 9
-- Messages per second and sender in each interval, one line per message type. Empty intervals
-- stay empty (date_bin_gapfill), so an outage shows as a break in the line.
-- With one message type selected, its nominal rate is added as a reference line (MAP, TIM and
-- RTCM 1 Hz; SPaT, SDSM, BSM and PSM 10 Hz), over all intervals so it continues through an outage.
WITH g AS (
  SELECT date_bin_gapfill(CAST(concat($__interval_ms, ' milliseconds') AS INTERVAL), time) AS time,
         msg_type,
         sum(messages) * 1000.0 / ($__interval_ms * greatest(count(DISTINCT sender_id), 1)) AS rate
  FROM message_rate
  WHERE $filters
  GROUP BY 1, 2
),
n AS (
  SELECT count(DISTINCT msg_type) AS types, max(CASE WHEN msg_type IN ('MAP', 'TIM', 'RTCM') THEN 1.0 ELSE 10.0 END) AS nominal
  FROM message_rate
  WHERE $filters
)
SELECT time AS time, msg_type AS message, rate AS rate FROM g
UNION ALL
SELECT g.time AS time, 'nominal' AS message, n.nominal AS rate FROM g CROSS JOIN n WHERE n.types = 1
ORDER BY 1
