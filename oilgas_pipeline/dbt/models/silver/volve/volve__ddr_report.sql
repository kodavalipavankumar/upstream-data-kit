-- One row per Volve daily drilling report, with WELL_KEY and the DOC_ID of the report's PDF, the citation for agents.
select
    r.* exclude (load_task_id),
    'VOLVE:' || r.wellbore_norm as well_key,
    pdf.doc_id as pdf_doc_id
from {{ source('volve', 'DDR_REPORT') }} r
left join {{ ref('documents__document') }} pdf on pdf.rel_path = r.pdf_rel_path
