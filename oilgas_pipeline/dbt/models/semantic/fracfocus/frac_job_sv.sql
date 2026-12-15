{{ config(enabled=target.type == 'snowflake', schema='AI', materialized='semantic_view', tags=['SV06']) }}
TABLES (
    f AS {{ ref('fct_frac_job') }},
    w AS {{ ref('dim_well') }} PRIMARY KEY (well_key)
)
RELATIONSHIPS (
    well_ref AS f(well_key) REFERENCES w(well_key)
)
FACTS (
    f.total_base_water_volume_gal_value AS f.total_base_water_volume_gal
)
DIMENSIONS (
    f.disclosure_id AS f.disclosure_id,
    f.job_start_date AS f.job_start_date,
    f.job_end_date AS f.job_end_date,
    f.job_year AS f.job_year,
    f.state_name AS f.state_name,
    f.county_name AS f.county_name,
    f.operator_name AS f.operator_name,
    f.date_quality AS f.date_quality,
    f.well_key AS f.well_key,
    w.well_name AS w.well_name WITH SYNONYMS ('well alias'),
    f.in_scope LABELS = (FILTER) AS (f.date_quality='ok')
)
METRICS (
    f.valid_disclosures AS count(case when f.date_quality='ok' then f.disclosure_id end) WITH SYNONYMS ('valid disclosures'),
    f.valid_wells AS count(distinct case when f.date_quality='ok' then f.well_key end),
    f.water_gal AS sum(case when f.date_quality='ok' and f.total_base_water_volume_gal>=0 then f.total_base_water_volume_gal end),
    f.median_gal AS median(case when f.date_quality='ok' and f.total_base_water_volume_gal>=0 then f.total_base_water_volume_gal end)
)
COMMENT = 'Valid dated FracFocus disclosures'
AI_SQL_GENERATION 'Valid dated FracFocus disclosures. Use disclosure operator and count distinct wells separately. Preserve NULLs and identify coverage.'
AI_VERIFIED_QUERIES (
    by_operator_year AS (
        QUESTION 'Show valid disclosures by operator and year'
        SQL 'SELECT * FROM SEMANTIC_VIEW({{ this }} DIMENSIONS f.operator_name, f.job_year METRICS f.valid_disclosures, f.valid_wells)'
    )
)
