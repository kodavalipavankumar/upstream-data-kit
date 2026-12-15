{{ config(enabled=target.type == 'snowflake', schema='AI', materialized='semantic_view', tags=['SV12']) }}
TABLES (
    f AS {{ ref('agg_frac_job_stage') }}
)
FACTS (
    f.total_base_water_volume_gal_value AS f.total_base_water_volume_gal,
    f.mapped_stages_value AS f.mapped_stages
)
DIMENSIONS (
    f.well_key AS f.well_key,
    f.hfts_well_id AS f.hfts_well_id,
    f.api_10 AS f.api_10,
    f.disclosure_id AS f.disclosure_id,
    f.job_start_date AS f.job_start_date,
    f.job_end_date AS f.job_end_date,
    f.match_status AS f.match_status,
    f.limitation AS f.limitation,
    f.in_scope LABELS = (FILTER) AS (f.match_status='MATCHED')
)
METRICS (
    f.job_proxy_gal AS case when count(*)=1 then max(f.estimated_gal_per_mapped_stage) end WITH SYNONYMS ('job proxy gal'),
    f.job_gallons AS case when count(*)=1 then max(f.total_base_water_volume_gal) end,
    f.mapped_count AS case when count(*)=1 then max(f.mapped_stages) end
)
COMMENT = 'One well and disclosure'
AI_SQL_GENERATION 'One well and disclosure. Matched proxy only. Never infer pumping rates, peer rank or causes. Preserve NULLs and identify coverage.'
AI_VERIFIED_QUERIES (
    by_well_key AS (
        QUESTION 'Show job proxy gal by well key'
        SQL 'SELECT * FROM SEMANTIC_VIEW({{ this }} DIMENSIONS f.well_key METRICS f.job_proxy_gal)'
    )
)
