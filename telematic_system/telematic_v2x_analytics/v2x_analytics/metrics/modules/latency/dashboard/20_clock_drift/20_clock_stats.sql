-- title: Clock stats | type: stats | unit: none | w: 5 | h: 9
-- From the latency floor (1st percentile per 1-minute window), with the fit in _clock_fit.sql:
--   Floor start / end   fitted floor at the start and end of the selected range:
--                       clock offset + shortest delay (not a clock offset on its own)
--   Drift               slope of the floor between corrections, ms per hour: the clock drift
--                       estimate
--   Drift rate          the same slope in ppm (1 ppm = 3.6 ms/h); synced clocks stay near 0
-- The fit is split at steps of the floor over 50 ms (a clock was set). They are not counted
-- here: a change of the sender's shortest delay of that size looks the same.
-- Drift needs 2 hours of data: n/a for less.
-- ESTIMATES: offset and delay can't be separated without an independent reference clock.
-- Values are pre-formatted text because each row has its own unit.
WITH
$include(_clock_fit.sql),
stretch_line AS (
  SELECT stretch, max(drift) AS drift, median(y - coalesce(drift, 0) * (x - x0)) AS level,
         min(x) - max(x0) AS t_from, max(x) - max(x0) AS t_to
  FROM fitted GROUP BY stretch
),
summary AS (
  SELECT max(drift) AS drift,
         max(CASE WHEN stretch = 0 THEN level + coalesce(drift, 0) * t_from END) AS floor_start,
         max(CASE WHEN is_last THEN level + coalesce(drift, 0) * t_to END)       AS floor_end
  FROM (SELECT stretch, drift, level, t_from, t_to, stretch = max(stretch) OVER () AS is_last FROM stretch_line)
  HAVING count(*) > 0
)
SELECT unnest(make_array('Floor start', 'Floor end', 'Drift', 'Drift rate'))                AS stat,
       unnest(make_array(concat(CAST(round(floor_start, 1) AS VARCHAR), ' ms'),
                         concat(CAST(round(floor_end, 1) AS VARCHAR), ' ms'),
                         coalesce(CAST(round(drift * 3600, 2) AS VARCHAR) || ' ms/h', 'n/a'),
                         coalesce(CAST(round(drift * 1000, 2) AS VARCHAR) || ' ppm', 'n/a')))   AS value,
       unnest(make_array(1, 2, 3, 4))                                                   AS ord
FROM summary
ORDER BY ord
