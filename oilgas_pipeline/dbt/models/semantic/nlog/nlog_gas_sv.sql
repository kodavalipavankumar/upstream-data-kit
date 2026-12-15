{{ config(enabled=target.type == 'snowflake', schema='AI', materialized='semantic_view', tags=['SV15']) }}
TABLES (
    f AS {{ ref('fct_gas_sample') }},
    w AS {{ ref('dim_well') }} PRIMARY KEY (well_key)
)
RELATIONSHIPS (
    well_ref AS f(well_key) REFERENCES w(well_key)
)
FACTS (
    f.species_reported_value AS f.species_reported,
    f.methane_value AS f.methane,
    f.ethane_value AS f.ethane,
    f.propane_value AS f.propane,
    f.co2_value AS f.co2,
    f.n2_value AS f.n2,
    f.h2s_value AS f.h2s,
    f.species_total_value AS f.species_total
)
DIMENSIONS (
    f.formation AS f.formation,
    f.sampling_date AS f.sampling_date,
    f.uwi AS f.uwi,
    f.well_key AS f.well_key,
    w.well_name AS w.well_name WITH SYNONYMS ('well alias')
)
METRICS (
    f.samples AS count(*) WITH SYNONYMS ('samples'),
    f.reported_species AS sum(f.species_reported),
    f.median_methane AS median(f.methane)
)
COMMENT = 'Sample composition with undeclared units'
AI_SQL_GENERATION 'Sample composition with undeclared units. Never equate to produced gas. Preserve NULLs and identify coverage.'
AI_VERIFIED_QUERIES (
    by_formation AS (
        QUESTION 'Show samples by formation'
        SQL 'SELECT * FROM SEMANTIC_VIEW({{ this }} DIMENSIONS f.formation METRICS f.samples)'
    )
)
