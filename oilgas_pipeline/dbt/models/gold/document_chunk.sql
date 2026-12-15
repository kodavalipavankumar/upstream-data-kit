{#- Incremental, so a rebuild merges into the same table: the Cortex Search service built on it keeps working
    (replacing a change-tracked table breaks the service). ponytail: chunks removed upstream stay; full-refresh to drop them. -#}
{% if var('release_id', '') or var('pr_id', '') %}
{{ config(materialized='table') }}
{% else %}
{{ config(materialized='incremental', unique_key=['doc_id', 'location', 'chunk_index'], on_schema_change='fail') }}
{% endif %}
-- One row per retrieval chunk: the search corpus. Cite with title, rel_path and page_number, or file_url.
select c.*, {{ stage_file_url('c.stage_path') }} as file_url
from {{ ref('documents__document_chunk') }} c
