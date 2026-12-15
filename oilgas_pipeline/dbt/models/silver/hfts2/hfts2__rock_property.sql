-- One row per depth sample of derived rock properties (third-party analysis, not direct measurement).
select w.well_key, r.* exclude (load_task_id)
from {{ source('hfts2', 'ROCK_PROPERTY') }} r
left join {{ ref('hfts2__well') }} w on w.well_id = r.well_id
