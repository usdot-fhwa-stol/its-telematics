-- title: Senders in the time range | type: table | unit: none | w: 24 | h: 6
-- seconds_with_data_pct: share of the seconds between first and last message that had a message
SELECT site, msg_type, sender_id, sum(messages) AS messages, CAST(sum(bytes) AS DOUBLE) / sum(messages) AS avg_bytes,
       min(time) AS first_seen, max(time) AS last_seen,
       count(*) * 100.0 / ((CAST(max(time) AS BIGINT) - CAST(min(time) AS BIGINT)) / 1e9 + 1) AS seconds_with_data_pct
FROM message_rate
WHERE $filters
GROUP BY 1, 2, 3
ORDER BY 1, 2, 3
