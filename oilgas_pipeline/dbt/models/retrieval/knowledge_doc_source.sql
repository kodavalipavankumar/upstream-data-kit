{{ config(schema='KNOWLEDGE', materialized='table', enabled=var('enable_corpus', false)) }}
select c.chunk_id,a.doc_id,a.revision_id,a.content_hash,a.title,a.stage_path,a.publisher,a.license_note,
       a.scope_name,a.domain,c.page_number,c.location,c.chunk_index,c.chunk_text
from {{ ref('approved_document_revisions') }} a
join {{ source('review','REFERENCE_CHUNKS') }} c on c.revision_id=a.revision_id and c.content_hash=a.content_hash
where a.scope_name='knowledge' and c.location is not null and trim(c.chunk_text)<>''
