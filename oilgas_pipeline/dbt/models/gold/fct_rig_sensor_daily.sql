-- One row per hole and publisher day of UT-GOM2-2 scientific methane-hydrate coring (an analog, not shale drilling).
-- Hours are counts of one-second samples; the time zone is unresolved.
select
    well_key, hole, report_day, max(source_kind) as source_kind, count(*) as seconds_recorded,
    max(total_depth_ft) as max_total_depth_ft,
    sum(case when flow_pumps_gpm > 0 then 1 else 0 end) / cast(3600 as double) as hours_pumps_flowing,
    sum(case when top_drive_speed_rpm > 0 then 1 else 0 end) / cast(3600 as double) as hours_top_drive_turning,
    avg(case when flow_pumps_gpm > 0 then standpipe_pressure_psi end) as avg_spp_when_flowing_psi,
    max(standpipe_pressure_psi) as max_spp_psi,
    avg(case when flow_pumps_gpm > 0 then flow_pumps_gpm end) as avg_flow_when_flowing_gpm
from {{ ref('rig_operations__rig_telemetry') }}
group by well_key, hole, report_day
