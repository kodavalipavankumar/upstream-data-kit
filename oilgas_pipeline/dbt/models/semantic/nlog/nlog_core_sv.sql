{{ config(enabled=target.type == 'snowflake', schema='AI', materialized='semantic_view', tags=['SV14']) }}
TABLES (
    f AS {{ ref('fct_core_plug') }},
    w AS {{ ref('dim_well') }} PRIMARY KEY (well_key)
)
RELATIONSHIPS (
    well_ref AS f(well_key) REFERENCES w(well_key)
)
FACTS (
    f.porosity_value AS f.porosity,
    f.hor_permeability_value AS f.hor_permeability,
    f.vert_permeability_value AS f.vert_permeability
)
DIMENSIONS (
    f.uwi AS f.uwi,
    f.strat_unit_nm AS f.strat_unit_nm,
    f.depth AS f.depth,
    f.well_key AS f.well_key,
    w.well_name AS w.well_name WITH SYNONYMS ('well alias')
)
METRICS (
    f.plug_count AS count(*) WITH SYNONYMS ('plug count'),
    f.median_porosity AS median(f.porosity),
    f.median_horizontal AS median(f.hor_permeability)
)
COMMENT = 'Core plugs'
AI_SQL_GENERATION 'Core plugs. Source units unverified. No production correlation. Preserve NULLs and identify coverage.'
AI_VERIFIED_QUERIES (
    by_uwi AS (
        QUESTION 'Show plug count by uwi'
        SQL 'SELECT * FROM SEMANTIC_VIEW({{ this }} DIMENSIONS f.uwi METRICS f.plug_count)'
    )
)
