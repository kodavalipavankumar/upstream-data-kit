-- One row per FracFocus disclosure (one fracturing job), with its job year, duration and a date-quality flag.
-- WELL_KEY = 'API:' + the first 10 API digits, the same key HFTS-2 wells use, so the two datasets meet in DIM_WELL.
select
    d.disclosure_id,
    'API:' || d.api_10 as well_key,
    d.api_number,
    d.api_10,
    d.state_name,
    d.county_name,
    d.operator_name,
    d.well_name,
    d.job_start_date,
    d.job_end_date,
    extract(year from d.job_start_date) as job_year,
    datediff('day', d.job_start_date, d.job_end_date) as job_duration_days,
    d.total_base_water_volume_gal,
    d.total_base_non_water_volume_gal,
    d.tvd as tvd_unit_unresolved,
    d.latitude,
    d.longitude,
    d.projection,
    d.ff_version,
    d.federal_well,
    d.indian_well,
    case when d.job_start_date is null or d.job_end_date is null then 'missing_date'
         when d.job_end_date < d.job_start_date then 'end_before_start'
         when d.job_start_date > {{ snapshot_date() }} or d.job_end_date > {{ snapshot_date() }} then 'future_date'
         when extract(year from d.job_start_date) < 2008 then 'date_before_registry_era'
         else 'ok' end as date_quality,
    count(*) over (partition by d.api_10, d.job_start_date) as disclosures_same_well_start,
    d.source_rel_path,
    d.source_record_no
from {{ source('fracfocus', 'DISCLOSURE') }} d
