-- One row per FracFocus registry record (disclosure x purpose x ingredient), with the job's well, date, state and
-- date_quality copied down from the disclosure. A listed supplier is not necessarily the fracturing contractor;
-- join DIM_SUPPLIER for the canonical spelling and the placeholder flag.
select
    i.disclosure_id, i.purpose_id, i.ingredients_id, j.well_key, j.job_start_date, j.job_year, j.state_name, j.date_quality,
    i.supplier_key, i.supplier, i.trade_name, i.purpose, i.cas_number, i.ingredient_name, i.ingredient_common_name,
    i.percent_high_additive, i.percent_hf_job, i.mass_ingredient_lb, i.claimant_company,
    i.source_rel_path, i.source_record_no
from {{ ref('fracfocus__registry_ingredient') }} i
join {{ ref('fracfocus__disclosure') }} j on j.disclosure_id = i.disclosure_id
