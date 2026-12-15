{{ config(enabled=target.type == 'snowflake', schema='AI', materialized='semantic_view', tags=['SV09']) }}
TABLES (
    f AS {{ ref('fct_frac_stage') }},
    w AS {{ ref('dim_well') }} PRIMARY KEY (well_key)
)
RELATIONSHIPS (
    well_ref AS f(well_key) REFERENCES w(well_key)
)
FACTS (
    f.hours_since_previous_stage_value AS f.hours_since_previous_stage,
    f.cluster_count_value AS f.cluster_count,
    f.perf_count_value AS f.perf_count
)
DIMENSIONS (
    f.monitored_well AS f.monitored_well,
    f.stage AS f.stage,
    f.stage_start_utc AS f.stage_start_utc,
    f.stage_date AS f.stage_date,
    f.well_key AS f.well_key,
    w.well_name AS w.well_name WITH SYNONYMS ('well alias')
)
METRICS (
    f.mapped_stage_count AS count(*) WITH SYNONYMS ('mapped stage count'),
    f.avg_gap_hours AS avg(f.hours_since_previous_stage),
    f.median_gap_hours AS median(f.hours_since_previous_stage)
)
COMMENT = 'One monitored well and stage'
AI_SQL_GENERATION 'One monitored well and stage. For mean intervals use avg_gap_hours by monitored_well and omit the initial NULL from the average. The logical fact is hours_since_previous_stage_value. No pumping or proppant history. Depth units undeclared. Preserve NULLs and identify coverage.'
AI_VERIFIED_QUERIES (
    mean_interstage_gap AS (
        QUESTION 'Mean hours between stage starts by monitored well'
        SQL 'SELECT * FROM SEMANTIC_VIEW({{ this }} DIMENSIONS f.monitored_well METRICS f.avg_gap_hours)'
    ),
    by_monitored_well AS (
        QUESTION 'Show mapped stage count by monitored well'
        SQL 'SELECT * FROM SEMANTIC_VIEW({{ this }} DIMENSIONS f.monitored_well METRICS f.mapped_stage_count)'
    )
)
