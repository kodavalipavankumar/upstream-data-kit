{{ config(enabled=target.type == 'snowflake', schema='AI', materialized='semantic_view', tags=['SV10']) }}
TABLES (
    f AS {{ ref('fct_rock_sample') }},
    w AS {{ ref('dim_well') }} PRIMARY KEY (well_key)
)
RELATIONSHIPS (
    well_ref AS f(well_key) REFERENCES w(well_key)
)
FACTS (
    f.bi_pct_value AS f.bi_pct,
    f.e_gpa_value AS f.e_gpa,
    f.pr_dyn_value AS f.pr_dyn
)
DIMENSIONS (
    f.well_id AS f.well_id,
    f.depth_md_ft AS f.depth_md_ft,
    f.inc_deg AS f.inc_deg,
    f.well_key AS f.well_key,
    w.well_name AS w.well_name WITH SYNONYMS ('well alias'),
    f.in_scope LABELS = (FILTER) AS (f.inc_deg>=85)
)
METRICS (
    f.valid_samples AS count(f.bi_pct) WITH SYNONYMS ('valid samples'),
    f.mean_brittleness_pct AS avg(f.bi_pct)
)
COMMENT = 'Rock samples by depth'
AI_SQL_GENERATION 'Rock samples by depth. Define lateral at inclination of at least 85 degrees. Avoid causal claims. Preserve NULLs and identify coverage.'
AI_VERIFIED_QUERIES (
    by_well_id AS (
        QUESTION 'Show valid samples by well id'
        SQL 'SELECT * FROM SEMANTIC_VIEW({{ this }} DIMENSIONS f.well_id METRICS f.valid_samples)'
    )
)
