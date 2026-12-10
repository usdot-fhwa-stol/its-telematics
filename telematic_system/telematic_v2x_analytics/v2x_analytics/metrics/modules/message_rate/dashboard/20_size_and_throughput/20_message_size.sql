-- title: Average message size over time | unit: decbytes | w: 12
SELECT date_bin_gapfill(CAST(concat($__interval_ms, ' milliseconds') AS INTERVAL), time) AS time,
       msg_type AS message,
       CAST(sum(bytes) AS DOUBLE) / sum(messages) AS message_size
FROM message_rate
WHERE $filters
GROUP BY 1, 2
ORDER BY 1
