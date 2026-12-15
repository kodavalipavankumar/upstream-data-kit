-- One row per equipment failure recorded in a Volve daily drilling report: reported events, not maintenance records.
-- Repair time and lost time are not available (in the source the repair time always equals the failure time).
select
    f.report_id, f.seq, f.well_key, f.wellbore_norm, r.report_date, r.rig_name_npd, f.equip_class,
    f.failure_utc, f.md, f.md_uom, f.description, r.pdf_doc_id
from {{ ref('volve__ddr_equip_failure') }} f
join {{ ref('volve__ddr_report') }} r on r.report_id = f.report_id
