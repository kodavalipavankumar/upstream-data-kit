-- Retrieval chunks with citation and attribution. Cleaning: HTML twins of daily reports are dropped
-- (preferred_for_retrieval), so are label-only fragments (under 50 characters with no digit), and identical
-- text appears once, cited to the first file; identical_chunks counts the copies.
select
    t.doc_id,
    t.source_dataset,
    t.rel_path,
    d.stage_path,
    d.title,
    d.doc_type,
    d.report_date,
    t.location_type,
    t.page_number,
    t.location,
    t.chunk_index,
    t.chunk_text,
    t.n_chars,
    t.extraction_method,
    d.ddr_report_id,
    d.wellbore_norm,
    d.hfts_well_id,
    d.rig_hole,
    d.well_key,
    a.publisher,
    a.license_note,
    count(*) over (partition by t.chunk_text) as identical_chunks
from {{ source('documents', 'DOCUMENT_TEXT') }} t
join {{ ref('documents__document') }} d on d.doc_id = t.doc_id
join {{ source('documents', 'SOURCE_ATTRIBUTION') }} a on a.source_dataset = t.source_dataset
where t.preferred_for_retrieval
  and not (t.n_chars < 50 and translate(t.chunk_text, '0123456789', '') = t.chunk_text)
qualify row_number() over (partition by t.chunk_text order by t.rel_path, t.location, t.chunk_index) = 1
