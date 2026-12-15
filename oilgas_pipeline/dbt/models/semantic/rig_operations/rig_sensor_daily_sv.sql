{{ config(enabled=target.type == 'snowflake', schema='AI', materialized='semantic_view', tags=['SV13']) }}
TABLES (
    f AS {{ ref('fct_rig_sensor_daily') }},
    w AS {{ ref('dim_well') }} PRIMARY KEY (well_key)
)
RELATIONSHIPS (
    well_ref AS f(well_key) REFERENCES w(well_key)
)
FACTS (
    f.seconds_recorded_value AS f.seconds_recorded,
    f.max_total_depth_ft_value AS f.max_total_depth_ft,
    f.hours_pumps_flowing_value AS f.hours_pumps_flowing,
    f.hours_top_drive_turning_value AS f.hours_top_drive_turning,
    f.max_spp_psi_value AS f.max_spp_psi
)
DIMENSIONS (
    f.hole AS f.hole,
    f.report_day AS f.report_day,
    f.source_kind AS f.source_kind,
    f.well_key AS f.well_key,
    w.well_name AS w.well_name WITH SYNONYMS ('well alias')
)
METRICS (
    f.recorded_seconds AS sum(f.seconds_recorded) WITH SYNONYMS ('recorded seconds'),
    f.peak_spp_psi AS max(f.max_spp_psi)
)
COMMENT = 'Hole-day recorded coverage'
AI_SQL_GENERATION 'Hole-day recorded coverage. Do not infer actual NPT. Preserve NULLs and identify coverage.'
AI_VERIFIED_QUERIES (
    by_hole AS (
        QUESTION 'Show recorded seconds by hole'
        SQL 'SELECT * FROM SEMANTIC_VIEW({{ this }} DIMENSIONS f.hole METRICS f.recorded_seconds)'
    )
)
