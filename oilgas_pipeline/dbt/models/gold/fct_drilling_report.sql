-- One row per Volve daily drilling report, with the real-time sensor data recorded inside the report's own period
-- (local midnight to local midnight), taken from the one log with the most core channel values. Reports with no
-- sensor data have NULL sensor columns. sensor_depth_gain_m is comparable with reported_distance_drilled.
with s as (
    select r.report_id, m.log_key, max(m.log_name) as sensor_log_name, count(*) as sensor_samples,
           count_if(m.on_bottom) as on_bottom_samples,
           median(case when m.on_bottom then m.rop_norm end) as median_on_bottom_rop_m_h,
           min(m.hole_depth_norm) as min_hole_depth_m, max(m.hole_depth_norm) as max_hole_depth_m
    from {{ ref('volve__ddr_report') }} r
    join {{ ref('volve__drilling_time') }} m
      on m.wellbore_norm = r.wellbore_norm and m.index_time_utc >= r.report_period_start_utc and m.index_time_utc < r.report_period_end_utc
    group by r.report_id, m.log_key
    qualify row_number() over (partition by r.report_id order by sum(m.core_values) desc, m.log_key) = 1
)
select
    r.report_id, r.well_key, r.wellbore_norm, r.report_date, r.report_no, r.version_kind,
    r.report_period_start_utc, r.report_period_end_utc, r.rig_name_npd, r.drill_contractor, r.operator,
    r.md as reported_md, r.md_uom, r.tvd as reported_tvd, r.tvd_uom,
    r.dist_drill as reported_distance_drilled, r.dist_drill_uom, r.dia_hole, r.dia_hole_uom,
    r.sum24_hr as summary_24h, r.forecast24_hr as forecast_24h,
    s.sensor_log_name, s.sensor_samples, s.on_bottom_samples, s.median_on_bottom_rop_m_h,
    s.max_hole_depth_m, s.max_hole_depth_m - s.min_hole_depth_m as sensor_depth_gain_m,
    r.pdf_doc_id, r.pdf_rel_path
from {{ ref('volve__ddr_report') }} r
left join s on s.report_id = r.report_id
