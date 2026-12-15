-- One row per stage in the published OptaSense fracture maps: timing and perforation geometry only.
-- Depth units are not declared in the source.
select
    w.well_key,
    f.monitored_well,
    f.stage,
    f.stage_start_utc,
    f.top_perf,
    f.bottom_perf,
    f.bottom_perf - f.top_perf as perforated_interval_length,
    f.cluster_count,
    f.perf_count,
    f.frac_1,
    f.frac_2,
    f.frac_3,
    datediff('minute', lag(f.stage_start_utc) over (partition by f.monitored_well order by f.stage), f.stage_start_utc) / cast(60 as double)
        as hours_since_previous_stage,
    f.source_rel_path,
    f.source_row
from {{ source('hfts2', 'FRACTURE_MAP') }} f
left join {{ ref('hfts2__well') }} w on w.well_id = f.monitored_well
