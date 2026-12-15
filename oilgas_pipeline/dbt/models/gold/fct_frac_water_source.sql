-- One row per water source reported on a FracFocus disclosure, with the job's well, date, state and date_quality.
-- Only some disclosures report water sources.
select
    w.water_source_id, w.disclosure_id, j.well_key, j.job_start_date, j.job_year, j.state_name, j.date_quality,
    w.water_source, w.percent_of_water, w.source_rel_path, w.source_record_no
from {{ ref('fracfocus__water_source') }} w
join {{ ref('fracfocus__disclosure') }} j on j.disclosure_id = w.disclosure_id
