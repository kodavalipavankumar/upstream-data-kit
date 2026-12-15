-- One row per NLOG core plug measurement. Porosity and permeability units are not declared in the files.
select 'NLOG:' || p.uwi as well_key, p.* exclude (load_task_id)
from {{ source('nlog', 'POROPERM') }} p
