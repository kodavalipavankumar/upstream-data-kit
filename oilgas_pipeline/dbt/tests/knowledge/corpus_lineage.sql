{{ config(enabled=var('enable_corpus', false)) }}
with hits as (
{% for scope in ['operations','completions','knowledge'] %}
  select doc_id,revision_id,content_hash,chunk_id,location,scope_name,'{{ scope }}' as expected
  from {{ ref(scope ~ '_doc_source') }}
  {% if not loop.last %}union all{% endif %}
{% endfor %}
), missing as (
    select doc_id from {{ ref('approved_document_revisions') }}
    except select doc_id from hits
)
select doc_id from missing
union all select 'empty approved corpus' where not exists (select 1 from hits)
union all select a.doc_id from {{ source('review','APPROVED_REVISIONS') }} a
where release_id='{{ var("release_id","") }}' and status='APPROVED' and effective_date<={{ snapshot_date() }}
and (nullif(trim(a.reviewer),'') is null or nullif(trim(a.title),'') is null
     or nullif(trim(a.publisher),'') is null or nullif(trim(a.license_note),'') is null
     or not exists (select 1 from {{ ref('approved_document_revisions') }} r where r.doc_id=a.doc_id and r.revision_id=a.revision_id))
union all
select doc_id from hits where chunk_id is null or location is null or scope_name<>expected
union all
select min(doc_id) from hits group by chunk_id having count(*)<>1
union all
select a.doc_id from {{ source('review','APPROVED_REVISIONS') }} a
where release_id='{{ var("release_id","") }}' and status='APPROVED' and effective_date<={{ snapshot_date() }}
group by a.doc_id having count(*)<>1 or count(reviewer)<>1
union all
select h.doc_id from hits h left join {{ ref('approved_document_revisions') }} a
on h.doc_id=a.doc_id and h.revision_id=a.revision_id and h.content_hash=a.content_hash
where a.doc_id is null
