{{ config(enabled=target.type == 'snowflake', schema='AI', materialized='semantic_view', tags=['SV04']) }}
TABLES (
    f AS {{ ref('fct_drilling_report') }},
    w AS {{ ref('dim_well') }} PRIMARY KEY (well_key)
)
RELATIONSHIPS (
    well_ref AS f(well_key) REFERENCES w(well_key)
)
FACTS (
    f.reported_md_value AS f.reported_md,
    f.reported_tvd_value AS f.reported_tvd,
    f.reported_distance_drilled_value AS f.reported_distance_drilled,
    f.sensor_samples_value AS f.sensor_samples
)
DIMENSIONS (
    f.report_id AS f.report_id,
    f.report_date AS f.report_date,
    f.md_uom AS f.md_uom,
    f.tvd_uom AS f.tvd_uom,
    f.dist_drill_uom AS f.dist_drill_uom,
    f.pdf_doc_id AS f.pdf_doc_id,
    f.well_key AS f.well_key,
    w.well_name AS w.well_name WITH SYNONYMS ('well alias'),
    f.in_scope LABELS = (FILTER) AS (f.md_uom='m')
)
METRICS (
    f.max_md_m AS max(case when f.md_uom='m' then f.reported_md end) WITH SYNONYMS ('max md m'),
    f.max_tvd_m AS max(case when f.tvd_uom='m' then f.reported_tvd end),
    f.distance_m AS sum(case when f.dist_drill_uom='m' then f.reported_distance_drilled end),
    f.reports AS count(distinct f.report_id),
    f.reports_with_sensors AS count(f.sensor_samples)
)
COMMENT = 'Daily reports'
AI_SQL_GENERATION 'Daily reports. Never add depths or combine unknown units. Preserve NULLs and identify coverage.'
AI_VERIFIED_QUERIES (
    by_report_id AS (
        QUESTION 'Show max md m by report id'
        SQL 'SELECT * FROM SEMANTIC_VIEW({{ this }} DIMENSIONS f.report_id METRICS f.max_md_m)'
    )
)
