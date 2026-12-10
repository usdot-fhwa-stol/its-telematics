-- title: Throughput over time | unit: bps | w: 12
-- Bits of encoded J2735 messages per second (transport headers not included), per message type.
SELECT date_bin_gapfill(CAST(concat($__interval_ms, ' milliseconds') AS INTERVAL), time) AS time,
       msg_type AS message,
       sum(bytes) * 8000.0 / $__interval_ms AS throughput
FROM message_rate
WHERE $filters
GROUP BY 1, 2
ORDER BY 1
