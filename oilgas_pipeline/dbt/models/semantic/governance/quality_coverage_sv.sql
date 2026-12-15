{{ config(enabled=target.type == 'snowflake', schema='AI', materialized='semantic_view', tags=['SV16a']) }}
TABLES (
    f AS {{ ref('rpt_data_quality_checks') }}
)
FACTS (
    f.rows_flagged_value AS f.rows_flagged,
    f.rows_checked_value AS f.rows_checked
)
DIMENSIONS (
    f.dataset AS f.dataset,
    f.check_name AS f.check_name,
    f.handling AS f.handling
)
METRICS (
    f.flagged AS case when count(*)=1 then max(f.rows_flagged) end WITH SYNONYMS ('flagged'),
    f.checked AS case when count(*)=1 then max(f.rows_checked) end
)
COMMENT = 'One quality check per dataset'
AI_SQL_GENERATION 'One quality check per dataset. No sums over overlapping checks. Preserve NULLs and identify coverage.'
AI_VERIFIED_QUERIES (
    by_dataset AS (
        QUESTION 'Show flagged by dataset'
        SQL 'SELECT * FROM SEMANTIC_VIEW({{ this }} DIMENSIONS f.dataset METRICS f.flagged)'
    )
)
