{{ config(enabled=target.type == 'snowflake', schema='AI', materialized='semantic_view', tags=['SV05b']) }}
TABLES (
    f AS {{ ref('fct_drilling_sensor_daily') }},
    w AS {{ ref('dim_well') }} PRIMARY KEY (well_key)
)
RELATIONSHIPS (
    well_ref AS f(well_key) REFERENCES w(well_key)
)
FACTS (
    f.samples_value AS f.samples,
    f.median_on_bottom_rop_m_h_value AS f.median_on_bottom_rop_m_h,
    f.median_on_bottom_wob_kn_value AS f.median_on_bottom_wob_kn,
    f.median_on_bottom_torque_knm_value AS f.median_on_bottom_torque_knm,
    f.max_spp_kpa_value AS f.max_spp_kpa
)
DIMENSIONS (
    f.wellbore_norm AS f.wellbore_norm,
    f.log_key AS f.log_key,
    f.day_utc AS f.day_utc,
    f.well_key AS f.well_key,
    w.well_name AS w.well_name WITH SYNONYMS ('well alias')
)
METRICS (
    f.total_samples AS sum(f.samples) WITH SYNONYMS ('total samples'),
    f.max_pressure_kpa AS max(f.max_spp_kpa),
    f.max_daily_median_rop AS max(f.median_on_bottom_rop_m_h)
)
COMMENT = 'Selected daily log per well'
AI_SQL_GENERATION 'Selected daily log per well. Do not average medians or infer interruptions. Preserve NULLs and identify coverage.'
AI_VERIFIED_QUERIES (
    by_wellbore_norm AS (
        QUESTION 'Show total samples by wellbore norm'
        SQL 'SELECT * FROM SEMANTIC_VIEW({{ this }} DIMENSIONS f.wellbore_norm METRICS f.total_samples)'
    )
)
