-- title: Clock stats (sender vs ODE) | type: stats | unit: none | w: 5 | h: 9
-- From the latency floor (1st percentile per 1-minute window), with the fit in _clock_fit.sql:
--   Floor start / end   fitted floor at the start and end of the selected range:
--                       clock offset + shortest delay (not a clock offset on its own)
--   Drift               slope of the floor between corrections, ms per hour: the drift of the
--                       sender's clock relative to the ODE's. Negative: the sender's runs fast.
--   Drift rate          the same slope in ppm (1 ppm = 3.6 ms/h). Near 0 means both clocks run at
--                       the same rate, not that they show the same time.
-- The fit is split at gaps in the data and at steps of the floor over 50 ms (a clock was set).
-- The steps are not counted here: a change of the sender's shortest delay of that size looks the same.
-- All four need one sender, and the drift 12 ten-minute points with data: n/a otherwise.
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
       unnest(make_array(coalesce(CAST(round(floor_start, 1) AS VARCHAR) || ' ms', 'n/a'),
                         coalesce(CAST(round(floor_end, 1) AS VARCHAR) || ' ms', 'n/a'),
                         coalesce(CAST(round(drift * 3600, 2) AS VARCHAR) || ' ms/h', 'n/a'),
                         coalesce(CAST(round(drift * 1000, 2) AS VARCHAR) || ' ppm', 'n/a')))   AS value,
       unnest(make_array(1, 2, 3, 4))                                                   AS ord
FROM summary
ORDER BY ord
