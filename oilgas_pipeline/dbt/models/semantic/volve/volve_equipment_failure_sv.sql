{{ config(enabled=target.type == 'snowflake', schema='AI', materialized='semantic_view', tags=['SV05a']) }}
TABLES (
    f AS {{ ref('fct_equipment_failure') }},
    w AS {{ ref('dim_well') }} PRIMARY KEY (well_key)
)
RELATIONSHIPS (
    well_ref AS f(well_key) REFERENCES w(well_key)
)
FACTS (
    f.md_value AS f.md
)
DIMENSIONS (
    f.report_id AS f.report_id,
    f.seq AS f.seq,
    f.report_date AS f.report_date,
    f.equip_class AS f.equip_class,
    f.pdf_doc_id AS f.pdf_doc_id,
    f.well_key AS f.well_key,
    w.well_name AS w.well_name WITH SYNONYMS ('well alias')
)
METRICS (
    f.failure_records AS count(*) WITH SYNONYMS ('failure records'),
    f.affected_reports AS count(distinct f.report_id)
)
COMMENT = 'Reported failures at report and sequence grain'
AI_SQL_GENERATION 'Reported failures at report and sequence grain. Keep sensor records separate. Preserve NULLs and identify coverage.'
AI_VERIFIED_QUERIES (
    by_report_id AS (
        QUESTION 'Show failure records by report id'
        SQL 'SELECT * FROM SEMANTIC_VIEW({{ this }} DIMENSIONS f.report_id METRICS f.failure_records)'
    )
)
