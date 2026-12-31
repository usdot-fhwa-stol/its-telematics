-- title: Latency floor over time (clock drift check) | type: timeseries | unit: ms | w: 19
-- Latency floor per window: the 1st percentile of end-to-end latency. The floor is the
-- sender-vs-receiver clock offset PLUS the shortest delay, so its LEVEL is not a clock offset.
-- Its TREND is: the shortest delay doesn't creep for hours, so a steady slope means at least
-- one clock is drifting.
-- trend = the drift between clock corrections, from the fit in _clock_fit.sql.
-- Meaningful for one sender (SPaT, SDSM); BSM / PSM from many devices mix their clocks.
-- Window = $__interval_ms, at least 1 minute so each floor has enough messages.
WITH display_floor AS (
  SELECT date_bin_gapfill(CAST(concat(greatest($__interval_ms, 60000), ' milliseconds') AS INTERVAL), time) AS time,
         approx_percentile_cont(latency_e2e_ms, 0.01)  AS latency_floor
  FROM latency
  WHERE $filters
  GROUP BY 1
),
$include(_clock_fit.sql),
stretch_line AS (
  SELECT stretch, max(drift) AS drift, max(x0) AS x0, median(y - coalesce(drift, 0) * (x - x0)) AS level,
         min(x) AS x_from
  FROM fitted GROUP BY stretch
),
stretch_range AS (
  SELECT stretch, drift, x0, level, x_from, lead(x_from) OVER (ORDER BY x_from) AS x_to FROM stretch_line
)
SELECT
  display_floor.time                                                       AS time,
  display_floor.latency_floor                                              AS latency_floor,
  CASE WHEN display_floor.latency_floor IS NOT NULL                        -- no trend where there is no data
       THEN line.level + line.drift * (to_unixtime(display_floor.time) - line.x0) END AS trend
FROM display_floor
LEFT JOIN stretch_range AS line
  ON (line.stretch = 0 OR to_unixtime(display_floor.time) >= line.x_from)
     AND (line.x_to IS NULL OR to_unixtime(display_floor.time) < line.x_to)
ORDER BY 1
