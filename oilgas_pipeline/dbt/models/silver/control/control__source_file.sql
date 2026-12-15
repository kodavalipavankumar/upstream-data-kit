-- One row per file found under the source folder, with how the pipeline classified and handled it.
select f.* exclude (load_task_id)
from {{ source('control', 'SOURCE_FILE') }} f
