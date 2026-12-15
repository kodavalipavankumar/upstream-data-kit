{{ config(enabled=target.type == 'snowflake', schema='AI', materialized='semantic_view', tags=['SV03']) }}
TABLES (
    f AS {{ ref('fct_drilling_activity') }},
    w AS {{ ref('dim_well') }} PRIMARY KEY (well_key)
)
RELATIONSHIPS (
    well_ref AS f(well_key) REFERENCES w(well_key)
)
FACTS (
    f.duration_hours_value AS f.duration_hours
)
DIMENSIONS (
    f.report_id AS f.report_id,
    f.seq AS f.seq,
    f.report_date AS f.report_date,
    f.rig_name_npd AS f.rig_name_npd,
    f.activity_class AS f.activity_class,
    f.activity_type AS f.activity_type,
    f.phase AS f.phase,
    f.pdf_doc_id AS f.pdf_doc_id,
    f.well_key AS f.well_key,
    w.well_name AS w.well_name WITH SYNONYMS ('well alias'),
    f.in_scope LABELS = (FILTER) AS (f.activity_class='interruption')
)
METRICS (
    f.reported_interruption_hours AS sum(case when f.activity_class='interruption' then f.duration_hours end) WITH SYNONYMS ('reported interruption hours'),
    f.reported_hours AS sum(f.duration_hours),
    f.interruption_share AS sum(case when f.activity_class='interruption' then f.duration_hours else 0 end)/nullif(sum(f.duration_hours),0),
    f.reports AS count(distinct f.report_id),
    f.wells AS count(distinct f.well_key)
)
COMMENT = 'Drilling activity intervals'
AI_SQL_GENERATION 'Drilling activity intervals. Use coded interruption hours. Financial costs are unavailable. Preserve NULLs and identify coverage.'
AI_VERIFIED_QUERIES (
    by_report_id AS (
        QUESTION 'Show reported interruption hours by report id'
        SQL 'SELECT * FROM SEMANTIC_VIEW({{ this }} DIMENSIONS f.report_id METRICS f.reported_interruption_hours)'
    )
)
