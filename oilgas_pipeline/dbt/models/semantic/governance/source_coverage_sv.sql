{{ config(enabled=target.type == 'snowflake', schema='AI', materialized='semantic_view', tags=['SV16b']) }}
TABLES (
    f AS {{ ref('rpt_source_coverage') }}
)
FACTS (
    f.files_value AS f.files,
    f.size_gb_value AS f.size_gb
)
DIMENSIONS (
    f.source_group AS f.source_group,
    f.classification AS f.classification,
    f.status AS f.status
)
METRICS (
    f.file_count AS sum(f.files) WITH SYNONYMS ('file count')
)
COMMENT = 'Inventory by source classification and status'
AI_SQL_GENERATION 'Inventory by source classification and status. No incident inference. Preserve NULLs and identify coverage.'
AI_VERIFIED_QUERIES (
    by_source_group AS (
        QUESTION 'Show file count by source group'
        SQL 'SELECT * FROM SEMANTIC_VIEW({{ this }} DIMENSIONS f.source_group METRICS f.file_count)'
    )
)
