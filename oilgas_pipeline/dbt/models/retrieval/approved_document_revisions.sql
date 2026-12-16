{{ config(schema='KNOWLEDGE', materialized='view' if var('review_digest','') else 'table', enabled=var('enable_corpus', false)) }}
select doc_id, revision_id, content_hash, stage_path, scope_name, domain, title, publisher, license_note
from {{ source('review','APPROVED_REVISIONS') }}
where release_id='{{ var("release_id","") }}' and status='APPROVED'
  and effective_date <= {{ snapshot_date() }} and nullif(trim(reviewer),'') is not null
  and length(content_hash)=64 and stage_path like content_hash || '/%'
qualify count(*) over (partition by doc_id)=1
