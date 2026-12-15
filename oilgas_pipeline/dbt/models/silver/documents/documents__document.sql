-- One row per original document file, with where it sits on the document stage and the well it is about.
-- stage_path is <dataset>/<DOC_ID><extension>, the name load_snowflake.py documents uploads it under.
-- Volve daily-report documents carry only a report id; their wellbore comes from the report.
select
    d.doc_id,
    d.source_dataset,
    d.rel_path,
    d.file_name,
    d.doc_type,
    d.title,
    d.title_source,
    d.report_date,
    d.n_locations,
    d.n_locations_with_text,
    d.n_locations_need_ocr,
    d.extraction_status,
    d.extraction_issue,
    d.preferred_for_retrieval,
    d.twin_rel_path,
    d.ddr_report_id,
    coalesce(d.wellbore_norm, r.wellbore_norm) as wellbore_norm,
    d.hfts_well_id,
    d.rig_hole,
    case when d.hfts_well_id is not null then w.well_key
         when d.rig_hole is not null then 'UT_GOM2:' || d.rig_hole
         when coalesce(d.wellbore_norm, r.wellbore_norm) is not null then 'VOLVE:' || coalesce(d.wellbore_norm, r.wellbore_norm)
    end as well_key,
    d.source_dataset || '/' || d.doc_id || '.' || lower(reverse(split_part(reverse(d.rel_path), '.', 1))) as stage_path,
    d.sha256
from {{ source('documents', 'DOCUMENT') }} d
left join {{ source('volve', 'DDR_REPORT') }} r on r.report_id = d.ddr_report_id
left join {{ ref('hfts2__well') }} w on w.well_id = d.hfts_well_id
