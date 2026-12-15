{{ config(enabled=target.type == 'snowflake', schema='AI', materialized='semantic_view', tags=['SV11']) }}
TABLES (
    f AS {{ ref('dim_document') }}
)
FACTS (
    f.n_locations_need_ocr_value AS f.n_locations_need_ocr
)
DIMENSIONS (
    f.doc_id AS f.doc_id,
    f.source_dataset AS f.source_dataset,
    f.doc_type AS f.doc_type,
    f.report_date AS f.report_date,
    f.extraction_status AS f.extraction_status
)
METRICS (
    f.documents AS count(distinct f.doc_id) WITH SYNONYMS ('documents'),
    f.ocr_locations AS sum(f.n_locations_need_ocr)
)
COMMENT = 'Original document metadata only'
AI_SQL_GENERATION 'Original document metadata only. Count distinct files and report OCR coverage. Preserve NULLs and identify coverage.'
AI_VERIFIED_QUERIES (
    by_doc_id AS (
        QUESTION 'Show documents by doc id'
        SQL 'SELECT * FROM SEMANTIC_VIEW({{ this }} DIMENSIONS f.doc_id METRICS f.documents)'
    )
)
