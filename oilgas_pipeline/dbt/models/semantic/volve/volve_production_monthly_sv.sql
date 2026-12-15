{{ config(enabled=target.type == 'snowflake', schema='AI', materialized='semantic_view', tags=['SV01']) }}
TABLES (
    f AS {{ ref('fct_production_monthly') }},
    w AS {{ ref('dim_well') }} PRIMARY KEY (well_key)
)
RELATIONSHIPS (
    well_ref AS f(well_key) REFERENCES w(well_key)
)
FACTS (
    f.oil_sm3_value AS f.oil_sm3,
    f.gas_sm3_value AS f.gas_sm3,
    f.water_sm3_value AS f.water_sm3,
    f.on_stream_hrs_value AS f.on_stream_hrs
)
DIMENSIONS (
    f.wellbore_norm AS f.wellbore_norm,
    f.month_start_date AS f.month_start_date,
    f.well_key AS f.well_key,
    w.well_name AS w.well_name WITH SYNONYMS ('well alias'),
    f.in_scope LABELS = (FILTER) AS (f.oil_sm3>0)
)
METRICS (
    f.total_oil_sm3 AS sum(f.oil_sm3) WITH SYNONYMS ('total oil sm3'),
    f.total_gas_sm3 AS sum(f.gas_sm3),
    f.total_water_sm3 AS sum(f.water_sm3),
    f.period_water_cut AS sum(f.water_sm3)/nullif(sum(f.oil_sm3)+sum(f.water_sm3),0),
    f.last_producing_month AS max(case when f.oil_sm3>0 then f.month_start_date end),
    f.stream_hours AS sum(f.on_stream_hrs)
)
COMMENT = 'Volve monthly wellbore production in Sm3'
AI_SQL_GENERATION 'Volve monthly wellbore production in Sm3. Use period_water_cut, the fractional ratio of summed water to summed water plus oil. Report missing coverage. In outer SELECT and ORDER BY use the unqualified output column names, without f or w prefixes. Preserve NULLs and identify coverage.'
AI_VERIFIED_QUERIES (
    by_wellbore_norm AS (
        QUESTION 'Show total oil sm3 by wellbore norm'
        SQL 'SELECT * FROM SEMANTIC_VIEW({{ this }} DIMENSIONS f.wellbore_norm METRICS f.total_oil_sm3)'
    ),
    water_by_wellbore AS (
        QUESTION 'Compare the period water fraction and liquid components for each Volve wellbore'
        SQL 'SELECT * FROM SEMANTIC_VIEW({{ this }} DIMENSIONS f.wellbore_norm METRICS f.total_oil_sm3, f.total_water_sm3, f.period_water_cut) ORDER BY period_water_cut DESC NULLS LAST'
    ),
    last_positive AS (
        QUESTION 'When did each Volve wellbore last produce oil?'
        SQL 'SELECT * FROM SEMANTIC_VIEW({{ this }} DIMENSIONS f.wellbore_norm METRICS f.last_producing_month)'
    )
)
