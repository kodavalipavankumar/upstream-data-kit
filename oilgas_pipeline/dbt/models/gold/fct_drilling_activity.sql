-- One row per activity interval in a Volve daily drilling report. activity_class and activity_type are the
-- operator's own code ('class -- type'); interruption hours are activity_class = 'interruption'.
-- Contractor and rig are as stated in the report; pdf_doc_id is the citation (DIM_DOCUMENT).
select
    a.report_id, a.seq, a.well_key, a.wellbore_norm, r.report_date, r.rig_name_npd, r.drill_contractor,
    a.dtim_start_utc, a.dtim_end_utc, a.duration_hours, a.md as md_at_end, a.md_uom, a.phase,
    a.proprietary_code, a.activity_class, a.activity_type, a.state, a.state_detail_activity, a.comments,
    r.pdf_doc_id
from {{ ref('volve__ddr_activity') }} a
join {{ ref('volve__ddr_report') }} r on r.report_id = a.report_id
