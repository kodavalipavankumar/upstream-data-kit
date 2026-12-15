{{ config(enabled=target.type == 'snowflake', schema='AI', materialized='semantic_view', tags=['SV07']) }}
TABLES (
    f AS {{ ref('fct_frac_ingredient') }},
    w AS {{ ref('dim_well') }} PRIMARY KEY (well_key),
    s AS {{ ref('dim_supplier') }} PRIMARY KEY (supplier_key)
)
RELATIONSHIPS (
    well_ref AS f(well_key) REFERENCES w(well_key),
    supplier_ref AS f(supplier_key) REFERENCES s(supplier_key)
)
FACTS (
    f.mass_ingredient_lb AS f.mass_ingredient_lb
)
DIMENSIONS (
    f.ingredients_id AS f.ingredients_id,
    f.purpose_id AS f.purpose_id,
    f.supplier_key AS f.supplier_key,
    f.ingredient_name AS f.ingredient_name,
    f.purpose AS f.purpose,
    f.supplier AS f.supplier,
    f.cas_number AS f.cas_number,
    f.job_year AS f.job_year,
    f.date_quality AS f.date_quality,
    f.disclosure_id AS f.disclosure_id,
    f.well_key AS f.well_key,
    w.hfts_well_id AS w.hfts_well_id,
    w.well_name AS w.well_name WITH SYNONYMS ('well alias'),
    s.canonical_supplier AS s.supplier,
    s.is_placeholder AS s.is_placeholder,
    f.in_scope LABELS = (FILTER) AS (f.date_quality='ok')
)
METRICS (
    f.ingredient_records AS count(case when f.date_quality='ok' and f.ingredients_id is not null and not s.is_placeholder then f.ingredients_id end) WITH SYNONYMS ('ingredient records'),
    f.reported_mass_lb AS sum(case when f.date_quality='ok' and f.ingredients_id is not null and not s.is_placeholder then f.mass_ingredient_lb end),
    f.disclosures AS count(distinct case when f.date_quality='ok' and f.ingredients_id is not null and not s.is_placeholder then f.disclosure_id end)
)
COMMENT = 'Ingredient source records'
AI_SQL_GENERATION 'For monitored wells filter w.hfts_well_id by the literal HFTS code. Return all requested ingredient groups with ingredient_records greater than zero. Use ingredient_records to count eligible registry rows. Limit to date_quality ok, non-null ingredients_id and is_placeholder false before grouping. For reported mass deduplicate disclosure_id, purpose_id, ingredients_id, ingredient_name and mass_ingredient_lb first. Supplier does not establish contractor. Preserve NULLs and identify coverage.'
AI_VERIFIED_QUERIES (
    by_monitored_lateral AS (
        QUESTION 'What mass in pounds was reported per ingredient and monitored well in eligible disclosures?'
        SQL 'SELECT * FROM SEMANTIC_VIEW({{ this }} DIMENSIONS w.hfts_well_id, f.ingredient_name METRICS f.ingredient_records, f.reported_mass_lb) WHERE hfts_well_id IS NOT NULL AND ingredient_records > 0'
    ),
    by_ingredient_name AS (
        QUESTION 'Show ingredient records by ingredient name'
        SQL 'SELECT * FROM SEMANTIC_VIEW({{ this }} DIMENSIONS f.ingredient_name METRICS f.ingredient_records)'
    )
)
