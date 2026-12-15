{{ config(schema='KNOWLEDGE', materialized='table', enabled=var('enable_corpus', false)) }}
select * from {{ ref('original_evidence') }}
where source_dataset in ('hfts2','fracfocus') and scope_name='completions'
