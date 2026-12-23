-- Questions about the blind runs, run by scripts/blind_sql.py on the database it builds.
-- median() is not built into SQLite; blind_sql.py adds it.
-- A "drop reason" count is a number of satellite scenes that were thrown away.
-- It is not the fraction of the sky that was cloudy.

-- name: scenes_dropped_by_climate
-- Average number of scenes dropped per item, by sensor and reason.
SELECT i.climate, r.sensor, r.reason,
       ROUND(1.0 * COUNT(*) / (SELECT COUNT(*) FROM item x WHERE x.climate = i.climate), 1) AS dropped_per_item
FROM receipt r JOIN item i ON i.run_id = r.run_id
GROUP BY i.climate, r.sensor, r.reason
HAVING dropped_per_item >= 1
ORDER BY i.climate, r.sensor, dropped_per_item DESC;

-- name: clear_periods_by_climate
-- How much usable optical data there was before each event, and what was detected.
SELECT climate,
       COUNT(*) AS events,
       median(n_pre) AS median_clear_periods_before,
       SUM(n_pre < 20) AS events_under_20,
       SUM(status = 'REAL') AS detected,
       SUM(status = 'CANT_TELL') AS cant_tell
FROM item
WHERE expected = 'REAL'
GROUP BY climate
ORDER BY climate;

-- name: cant_tell_reason_by_climate
-- The first check that failed, for items the app could not call.
SELECT climate,
       CASE
         WHEN first_reason LIKE '%usable control cells%' THEN 'too few control areas'
         WHEN first_reason LIKE '%observation periods before%' THEN 'too few clear periods before'
         WHEN first_reason LIKE '%does not track%' THEN 'controls did not track the area'
         WHEN first_reason LIKE '%interval is too wide%' THEN 'interval too wide'
         WHEN first_reason LIKE '%too often%' THEN 'placebo cells moved as much'
         WHEN first_reason LIKE '%fake date%' THEN 'fake-date test fired'
         ELSE 'other'
       END AS reason,
       SUM(expected = 'REAL') AS events,
       SUM(expected <> 'REAL') AS no_change_boxes
FROM item
WHERE status = 'CANT_TELL'
GROUP BY climate, reason
ORDER BY climate, events DESC, no_change_boxes DESC;

-- name: interval_width_by_data
-- Width of the saved 90% NDVI interval, by number of clear periods before the event
-- and number of control areas. NDVI only, so that widths are in the same units.
SELECT CASE WHEN s.n_pre < 20 THEN 'a: under 20' WHEN s.n_pre < 40 THEN 'b: 20 to 39'
            WHEN s.n_pre < 60 THEN 'c: 40 to 59' ELSE 'd: 60 or more' END AS clear_periods_before,
       CASE WHEN s.n_donors < 20 THEN 'a: under 20' WHEN s.n_donors < 60 THEN 'b: 20 to 59'
            ELSE 'c: 60 or more' END AS control_areas,
       COUNT(*) AS items,
       ROUND(median(s.hi - s.lo), 3) AS median_width
FROM signal s JOIN item i ON i.run_id = s.run_id
WHERE s.signal = 'NDVI' AND i.lead = 'NDVI'
GROUP BY clear_periods_before, control_areas
ORDER BY clear_periods_before, control_areas;

-- name: verdict_against_same_month
-- The app's verdict beside the simple same-month rule (means, drop above 0.05).
SELECT expected,
       status,
       SUM(seasonal_drop > 0.05) AS same_month_says_change,
       SUM(seasonal_drop <= 0.05) AS same_month_says_no_change,
       SUM(seasonal_drop IS NULL) AS no_optical_series
FROM item
GROUP BY expected, status
ORDER BY expected DESC, status;
