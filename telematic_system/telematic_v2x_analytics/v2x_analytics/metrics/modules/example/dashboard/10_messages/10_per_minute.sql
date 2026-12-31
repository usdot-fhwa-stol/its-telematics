-- title: Messages per minute, by message type
SELECT time, msg_type, sum(messages) AS messages
FROM example
WHERE $filters
GROUP BY 1, 2
ORDER BY 1
