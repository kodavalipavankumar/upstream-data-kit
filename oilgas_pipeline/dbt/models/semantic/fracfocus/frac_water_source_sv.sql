{{ config(enabled=target.type == 'snowflake', schema='AI', materialized='semantic_view', tags=['SV08']) }}
TABLES (
    f AS {{ ref('fct_frac_water_source') }},
    w AS {{ ref('dim_well') }} PRIMARY KEY (well_key)
)
RELATIONSHIPS (
    well_ref AS f(well_key) REFERENCES w(well_key)
)
FACTS (
    f.percent_of_water_value AS f.percent_of_water
)
DIMENSIONS (
    f.water_source_id AS f.water_source_id,
    f.state_name AS f.state_name,
    f.water_source AS f.water_source,
    f.job_year AS f.job_year,
    f.date_quality AS f.date_quality,
    f.well_key AS f.well_key,
    w.well_name AS w.well_name WITH SYNONYMS ('well alias'),
    f.in_scope LABELS = (FILTER) AS (f.date_quality='ok')
)
METRICS (
    f.source_records AS count(case when f.date_quality='ok' and nullif(trim(f.water_source),'') is not null then f.water_source_id end) WITH SYNONYMS ('source records'),
    f.produced_record_share AS cast(count(case when f.date_quality='ok' and f.water_source ilike '%produced%' then 1 end) as double)/nullif(count(case when f.date_quality='ok' and nullif(trim(f.water_source),'') is not null then 1 end),0),
    f.disclosures AS count(distinct case when f.date_quality='ok' and nullif(trim(f.water_source),'') is not null then f.disclosure_id end)
)
COMMENT = 'Produced water share counts reported source records. Use the declared produced_record_share metric at full precision. For physical SQL cast the numerator count to DOUBLE before division. A fixed point average rounds the fraction.'
AI_SQL_GENERATION 'Produced water share counts reported source records. Volume share is unavailable. Preserve NULLs and identify coverage.'
AI_VERIFIED_QUERIES (
    by_water_source_id AS (
        QUESTION 'Show source records by water source id'
        SQL 'SELECT * FROM SEMANTIC_VIEW({{ this }} DIMENSIONS f.water_source_id METRICS f.source_records)'
    ),
    share_by_state AS (
        QUESTION 'Compare produced water source record fractions and reporting coverage by state'
        SQL 'SELECT * FROM SEMANTIC_VIEW({{ this }} DIMENSIONS f.state_name METRICS f.source_records, f.produced_record_share)'
    )
)
