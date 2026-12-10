-- title: Messages by site | type: table
SELECT site, msg_type, sum(messages) AS messages
FROM example
WHERE $filters
GROUP BY 1, 2
ORDER BY 1, 2
