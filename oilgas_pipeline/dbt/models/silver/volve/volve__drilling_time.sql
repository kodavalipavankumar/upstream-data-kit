-- One row per WITSML time-log row, normalized channels only (the _norm columns are NULL for unresolved units
-- and for values outside physical limits). on_bottom: ROP > 0, WOB > 0 and bit within 1 m of hole depth.
-- core_values counts the seven core channels present, used to pick one log when logs overlap.
select
    d.wellbore_norm,
    'VOLVE:' || d.wellbore_norm as well_key,
    d.log_key,
    d.part_id,
    d.log_name,
    d.service_company,
    d.index_time_utc,
    cast(d.index_time_utc as date) as day_utc,
    d.hole_depth_norm, d.bit_depth_norm, d.hookload_norm, d.wob_norm, d.torque_norm, d.surface_rpm_norm,
    d.standpipe_pressure_norm, d.flow_in_norm, d.rop_norm,
    coalesce(d.rop_norm > 0 and d.wob_norm > 0 and abs(d.hole_depth_norm - d.bit_depth_norm) < 1, false) as on_bottom,
    case when d.hookload_norm is not null then 1 else 0 end + case when d.wob_norm is not null then 1 else 0 end
      + case when d.torque_norm is not null then 1 else 0 end + case when d.surface_rpm_norm is not null then 1 else 0 end
      + case when d.standpipe_pressure_norm is not null then 1 else 0 end + case when d.flow_in_norm is not null then 1 else 0 end
      + case when d.rop_norm is not null then 1 else 0 end as core_values
from {{ source('volve', 'WITSML_DRILLING_TIME') }} d
