{{ config(schema='KNOWLEDGE', materialized='table', enabled=var('enable_corpus', false)) }}
-- Preserve document identity before deduplication. Number decoded text lines after parser normalization.
with reviewed as (
    select a.doc_id,a.revision_id,a.content_hash,a.title,a.stage_path,a.publisher,a.license_note,a.scope_name,a.domain,
           d.source_dataset,d.well_key,d.ddr_report_id,d.report_date,t.page_number,t.location as original_location,
           t.chunk_index,t.chunk_text,1+length(t.chunk_text)-length(replace(t.chunk_text,chr(10),'')) as n_lines,
           t.n_chars
    from {{ ref('approved_document_revisions') }} a
    join {{ ref('dim_document') }} d on a.doc_id=d.doc_id and a.content_hash=d.sha256
    join {{ source('documents','DOCUMENT_TEXT') }} t on d.doc_id=t.doc_id and d.source_dataset=t.source_dataset
    where t.preferred_for_retrieval and t.location is not null
), numbered as (
    select *,sum(n_lines) over(partition by doc_id,revision_id,original_location order by chunk_index
        rows between unbounded preceding and current row) as last_line
    from reviewed
), located as (
    select *,case when original_location='whole file'
        then 'normalized lines ' || cast(last_line-n_lines+1 as varchar) || '-' || cast(last_line as varchar)
        else original_location end as location
    from numbered
)
select {{ evidence_hash("concat_ws('|',revision_id,location,cast(chunk_index as varchar),chunk_text)") }} as chunk_id,
       doc_id,revision_id,content_hash,title,stage_path,publisher,license_note,scope_name,domain,
       source_dataset,well_key,ddr_report_id,report_date,page_number,location,chunk_index,chunk_text
from located
where trim(chunk_text)<>''
and not (n_chars<50 and translate(chunk_text,'0123456789','')=chunk_text)
