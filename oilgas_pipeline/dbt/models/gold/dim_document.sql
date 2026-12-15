-- One row per original document file (PDF, HTML, text, workbook) uploaded to the document stage.
-- file_url is the permanent stage URL (Snowflake only), the link an agent returns as its citation.
select d.*, {{ stage_file_url('d.stage_path') }} as file_url
from {{ ref('documents__document') }} d
