-- One row per Volve wellbore and day, as published, with WELL_KEY.
select p.* exclude (load_task_id), 'VOLVE:' || p.wellbore_norm as well_key
from {{ source('volve', 'PRODUCTION_DAILY') }} p
