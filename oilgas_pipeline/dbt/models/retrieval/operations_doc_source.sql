{{ config(schema='KNOWLEDGE', materialized='table', enabled=var('enable_corpus', false)) }}
select e.* from {{ ref('original_evidence') }} e
join {{ ref('fct_drilling_report') }} r on r.report_id=e.ddr_report_id and r.pdf_doc_id=e.doc_id
and r.well_key=e.well_key and r.report_date=e.report_date
where e.scope_name='operations' and e.source_dataset='volve' and e.page_number is not null
