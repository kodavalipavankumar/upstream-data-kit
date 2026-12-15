{{ config(schema='KNOWLEDGE', materialized='table', enabled=var('enable_corpus', false)) }}
-- Reuse original extracted text to preserve all document identities lost in global de-duplication.
select {{ evidence_hash("concat_ws('|',a.revision_id,t.location,cast(t.chunk_index as varchar),t.chunk_text)") }} as chunk_id,
       a.doc_id,a.revision_id,a.content_hash,a.title,a.stage_path,a.publisher,a.license_note,a.scope_name,a.domain,
       d.source_dataset,d.well_key,d.ddr_report_id,d.report_date,t.page_number,t.location,t.chunk_index,t.chunk_text
from {{ ref('approved_document_revisions') }} a
join {{ ref('dim_document') }} d on a.doc_id=d.doc_id and a.content_hash=d.sha256
join {{ source('documents','DOCUMENT_TEXT') }} t on d.doc_id=t.doc_id and d.source_dataset=t.source_dataset
where t.preferred_for_retrieval and trim(t.chunk_text)<>'' and t.location is not null
and not (t.n_chars<50 and translate(t.chunk_text,'0123456789','')=t.chunk_text)
