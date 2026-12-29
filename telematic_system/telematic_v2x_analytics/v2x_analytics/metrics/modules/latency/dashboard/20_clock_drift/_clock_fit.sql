-- The clock drift fit that the panels of this section share: the drift between clock corrections
-- (steps of 60 ms to 1 s were seen), from the 1-minute latency floor.
--   rough slope  median of the least-squares slopes of the 1-minute floor in each period (a
--                12th of the data's span, 10 minutes to 1 hour; periods less than half full
--                are left out): the period holding a correction is one outlier
--   correction   a step over 50 ms between a 10-minute median of the floor and the one two
--                before it, beyond what the rough slope explains, so drift over a data gap is
--                not one. A change of the sender's shortest delay of that size looks the same.
--   drift        one least-squares slope through the 10-minute medians, with the line's level
--                fitted again after each correction
-- No drift under 2 hours of data: the floor wanders about 10 ms, which hides it.
-- Each CTE is used once: a CTE used twice reads the table twice, and long ranges ran out of
-- query memory.
-- x = time in seconds, y = floor in ms, stretch = the time between two corrections.
minute_floor AS (
  SELECT CAST(to_unixtime(date_bin(INTERVAL '1 minute', time)) AS DOUBLE) AS x,
         approx_percentile_cont(latency_e2e_ms, 0.01) AS floor_ms
  FROM latency
  WHERE $filters
  GROUP BY 1
),
with_span AS (
  SELECT x, floor_ms, min(x) OVER () AS x0, max(x) OVER () - min(x) OVER () + 60 AS span
  FROM minute_floor
),
with_period AS (
  SELECT x, floor_ms, x0, span, least(3600, greatest(600, span / 12)) AS period_s,
         floor((x - x0) / least(3600, greatest(600, span / 12))) AS period
  FROM with_span
),
period_slope AS (
  SELECT x, floor_ms, x0, span,
         CASE WHEN x = min(x) OVER (PARTITION BY period) AND count(*) OVER (PARTITION BY period) >= period_s / 120
              THEN regr_slope(floor_ms, x - x0) OVER (PARTITION BY period) END AS slope
  FROM with_period
),
rough_slope AS (
  SELECT x, floor_ms, x0, span, coalesce(median(slope) OVER (), 0) AS rough
  FROM period_slope
),
ten_minute_floor AS (
  SELECT floor(x / 600) * 600 AS x, median(floor_ms) AS y, max(rough) AS rough, max(x0) AS x0, max(span) AS span
  FROM rough_slope GROUP BY 1
),
jumps AS (
  -- against the point two before: a step that falls inside a 10-minute point is then seen whole
  SELECT x, y, x0, span,
         coalesce(abs(y - lag(y, 2) OVER (ORDER BY x) - rough * (x - lag(x, 2) OVER (ORDER BY x))) > 50,
                  false) AS jump
  FROM ten_minute_floor
),
stretches AS (
  -- a step shows as two or three jumps in a row: one correction
  SELECT x, y, x0, span, jump,
         sum(CASE WHEN jump AND NOT after_jump THEN 1 ELSE 0 END) OVER (ORDER BY x) AS stretch
  FROM (SELECT x, y, x0, span, jump, coalesce(lag(jump) OVER (ORDER BY x), false) AS after_jump FROM jumps)
),
centred AS (
  SELECT x, y, x0, span, stretch,
         CASE WHEN NOT jump THEN x - avg(CASE WHEN NOT jump THEN x END) OVER (PARTITION BY stretch) END AS dx,
         CASE WHEN NOT jump THEN y - avg(CASE WHEN NOT jump THEN y END) OVER (PARTITION BY stretch) END AS dy
  FROM stretches
),
fitted AS (
  SELECT x, y, x0, stretch,
         CASE WHEN span >= 7200 THEN sum(dx * dy) OVER () / nullif(sum(dx * dx) OVER (), 0) END AS drift
  FROM centred
)
