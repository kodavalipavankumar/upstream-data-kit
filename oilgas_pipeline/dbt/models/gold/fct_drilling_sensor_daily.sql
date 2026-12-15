-- One row per Volve wellbore and UTC day from the single WITSML log with the most core channel values, so
-- overlapping logs are not double counted. On-bottom: ROP > 0, WOB > 0 and bit within 1 m of hole depth.
-- On-bottom metrics are medians because the source ROP channels contain large spikes. Units: m/h, kN, rpm, kN.m, kPa, L/min, m.
select
    well_key, wellbore_norm, day_utc, log_key, max(log_name) as log_name, max(service_company) as service_company,
    count(*) as samples, sum(core_values) as core_channel_values, count_if(on_bottom) as on_bottom_samples,
    median(case when on_bottom then rop_norm end) as median_on_bottom_rop_m_h,
    median(case when on_bottom then wob_norm end) as median_on_bottom_wob_kn,
    median(case when on_bottom then surface_rpm_norm end) as median_on_bottom_rpm,
    median(case when on_bottom then torque_norm end) as median_on_bottom_torque_knm,
    avg(standpipe_pressure_norm) as avg_spp_kpa, max(standpipe_pressure_norm) as max_spp_kpa,
    avg(flow_in_norm) as avg_flow_in_l_min, max(hole_depth_norm) as max_hole_depth_m
from {{ ref('volve__drilling_time') }}
group by well_key, wellbore_norm, day_utc, log_key
qualify row_number() over (partition by wellbore_norm, day_utc order by sum(core_values) desc, log_key) = 1
