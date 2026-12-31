-- The clock drift fit that the panels of this section share: the drift between clock corrections
-- (steps of 60 ms to 1 s were seen), from the 1-minute latency floor.
--   session      the data between two gaps of over 10 minutes. A clock can be set during a gap, so
--                nothing is compared across one.
--   rough slope  median of the changes between neighbouring 10-minute medians of the floor: a
--                correction touches one or two of them, so it can't dominate the median
--   correction   a step over 50 ms between a 10-minute median and the one two before it, beyond
--                what the rough slope explains. A change of the sender's shortest delay of that
--                size looks the same.
--   drift        one least-squares slope through the 10-minute medians, with the line's level
--                fitted again in each session and after each correction. The points of a step, and
--                the one before it (it can hold part of the step), are left out.
-- No drift with fewer than 12 usable 10-minute points, and no values at all with more than one
-- sender: their clocks can't be fitted as one.
-- Each CTE is used once: a CTE used twice reads the table twice, and long ranges ran out of
-- query memory.
-- x = time in seconds, y = floor in ms, stretch = the time between two corrections or gaps.
minute_floor AS (
  SELECT CAST(to_unixtime(date_bin(INTERVAL '1 minute', time)) AS DOUBLE) AS x,
         approx_percentile_cont(latency_e2e_ms, 0.01) AS floor_ms,
         concat(min(source), '|', min(msg_type), '|', coalesce(min(sender_id), '')) AS s_min,
         concat(max(source), '|', max(msg_type), '|', coalesce(max(sender_id), '')) AS s_max
  FROM latency
  WHERE $filters
  GROUP BY 1
),
ten_minute_floor AS (
  SELECT floor(x / 600) * 600 AS x, median(floor_ms) AS y, min(s_min) AS s_min, max(s_max) AS s_max
  FROM minute_floor GROUP BY 1
),
sessions AS (
  SELECT x, y, min(x) OVER () AS x0, min(s_min) OVER () = max(s_max) OVER () AS one_sender,
         sum(after_gap) OVER (ORDER BY x) AS session
  FROM (SELECT x, y, s_min, s_max, CASE WHEN x - lag(x) OVER (ORDER BY x) > 1200 THEN 1 ELSE 0 END AS after_gap
        FROM ten_minute_floor)
),
steps AS (
  SELECT x, y, x0, one_sender, session,
         (y - lag(y) OVER (PARTITION BY session ORDER BY x)) / (x - lag(x) OVER (PARTITION BY session ORDER BY x)) AS slope
  FROM sessions
),
rough_slope AS (
  SELECT x, y, x0, one_sender, session, coalesce(median(slope) OVER (), 0) AS rough FROM steps
),
jumps AS (
  -- against the point two before: a step that falls inside a 10-minute point is then seen whole
  SELECT x, y, x0, one_sender, session,
         coalesce(abs(y - lag(y, 2) OVER (PARTITION BY session ORDER BY x)
                      - rough * (x - lag(x, 2) OVER (PARTITION BY session ORDER BY x))) > 50, false) AS jump
  FROM rough_slope
),
stretches AS (
  -- a step shows as two or three jumps in a row: one correction
  SELECT x, y, x0, one_sender, NOT (jump OR before_jump) AS usable,
         sum(CASE WHEN (first_point AND x > x0) OR (jump AND NOT after_jump) THEN 1 ELSE 0 END) OVER (ORDER BY x) AS stretch
  FROM (SELECT x, y, x0, one_sender, jump,
               lag(x) OVER (PARTITION BY session ORDER BY x) IS NULL AS first_point,
               coalesce(lag(jump) OVER (PARTITION BY session ORDER BY x), false) AS after_jump,
               coalesce(lead(jump) OVER (PARTITION BY session ORDER BY x), false) AS before_jump
        FROM jumps)
),
centred AS (
  SELECT x, x0, stretch, one_sender, count(CASE WHEN usable THEN 1 END) OVER () AS points,
         -- y sets the line's level: usable points only, unless the stretch has none
         CASE WHEN one_sender AND (usable OR count(CASE WHEN usable THEN 1 END) OVER (PARTITION BY stretch) = 0) THEN y END AS y,
         CASE WHEN usable THEN x - avg(CASE WHEN usable THEN x END) OVER (PARTITION BY stretch) END AS dx,
         CASE WHEN usable THEN y - avg(CASE WHEN usable THEN y END) OVER (PARTITION BY stretch) END AS dy
  FROM stretches
),
fitted AS (
  SELECT x, y, x0, stretch,
         CASE WHEN points >= 12 AND one_sender
              THEN sum(dx * dy) OVER () / nullif(sum(dx * dx) OVER (), 0) END AS drift
  FROM centred
)
