-- Optional fleet KPI CTAS (reference). Prefer: python scripts/setup_athena.py --fleet-kpi
-- Requires: Glue DB vcomm_analytics, drive_agg, all_violations, and S3 write permissions.

-- fleet_monthly_kpi: total_km = SUM(distance)/1000; total_seconds = COUNT(*) (not SUM(time_diff))
-- fleet_weekday_kpi: violations per (year_month, dow_il) Israel local
-- fleet_hour_kpi: violations per (year_month, hour_il) Israel local
-- fleet_daily_kpi: violations per (date_il, violation_type) for spike charts
