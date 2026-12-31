-- title: Longest silences (5 s or more) | type: table | unit: s | w: 24
-- The table has a row per second with messages, so a silence is the distance to the next row.
-- No next row: silent until the end of the time range (resumed is empty), which for a live
-- stream is the few minutes the data takes to arrive.
SELECT site, msg_type, sender_id, time AS last_message, resumed,
       (coalesce(CAST(resumed AS BIGINT), CAST($__timeTo AS BIGINT)) - CAST(time AS BIGINT)) / 1e9 - 1 AS silence
FROM (SELECT site, msg_type, sender_id, time, lead(time) OVER (PARTITION BY source, msg_type, site, sender_id ORDER BY time) AS resumed
      FROM message_rate
      WHERE $filters)
WHERE (coalesce(CAST(resumed AS BIGINT), CAST($__timeTo AS BIGINT)) - CAST(time AS BIGINT)) / 1e9 - 1 >= 5
ORDER BY silence DESC
LIMIT 100
