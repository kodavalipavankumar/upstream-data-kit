-- One row per reported activity interval. The operator's code 'class -- type' is split into two columns.
select
    a.* exclude (load_task_id),
    'VOLVE:' || a.wellbore_norm as well_key,
    datediff('second', a.dtim_start_utc, a.dtim_end_utc) / cast(3600 as double) as duration_hours,
    split_part(a.proprietary_code, ' -- ', 1) as activity_class,
    split_part(a.proprietary_code, ' -- ', 2) as activity_type
from {{ source('volve', 'DDR_ACTIVITY') }} a
