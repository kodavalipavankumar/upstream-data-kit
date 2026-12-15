{{ config(enabled=target.type == 'snowflake', schema='AI', materialized='semantic_view', tags=['SV02']) }}
TABLES (
    f AS {{ ref('fct_production_daily') }},
    w AS {{ ref('dim_well') }} PRIMARY KEY (well_key)
)
RELATIONSHIPS (
    well_ref AS f(well_key) REFERENCES w(well_key)
)
FACTS (
    f.oil_vol_value AS f.oil_vol,
    f.gas_vol_value AS f.gas_vol,
    f.water_vol_value AS f.water_vol,
    f.water_injected_vol_value AS f.water_injected_vol,
    f.on_stream_hrs_value AS f.on_stream_hrs
)
DIMENSIONS (
    f.wellbore_norm AS f.wellbore_norm,
    f.prod_date AS f.prod_date,
    f.flow_kind AS f.flow_kind,
    f.well_type AS f.well_type,
    f.well_key AS f.well_key,
    w.well_name AS w.well_name WITH SYNONYMS ('well alias'),
    f.in_scope LABELS = (FILTER) AS (f.flow_kind='production')
)
METRICS (
    f.produced_oil AS sum(case when f.flow_kind='production' then f.oil_vol end) WITH SYNONYMS ('produced oil'),
    f.injected_water AS sum(case when f.flow_kind='injection' then f.water_injected_vol end),
    f.produced_water AS sum(case when f.flow_kind='production' then f.water_vol end),
    f.produced_gas AS sum(case when f.flow_kind='production' then f.gas_vol end)
)
COMMENT = 'Daily volumes have undeclared units'
AI_SQL_GENERATION 'Daily volumes have undeclared units. Separate injection from production by flow kind. Preserve NULLs and identify coverage.'
AI_VERIFIED_QUERIES (
    by_wellbore_norm AS (
        QUESTION 'Show produced oil by wellbore norm'
        SQL 'SELECT * FROM SEMANTIC_VIEW({{ this }} DIMENSIONS f.wellbore_norm METRICS f.produced_oil)'
    )
)
