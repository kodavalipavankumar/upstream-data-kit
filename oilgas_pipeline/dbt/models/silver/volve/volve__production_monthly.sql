-- One row per Volve wellbore and month, Sm3, with the month's first day and water cut = water / (oil + water).
select
    p.* exclude (load_task_id),
    'VOLVE:' || p.wellbore_norm as well_key,
    cast(cast(p.prod_year as varchar) || '-' || lpad(cast(p.prod_month as varchar), 2, '0') || '-01' as date) as month_start_date,
    case when coalesce(p.oil_sm3, 0) + coalesce(p.water_sm3, 0) > 0
         then p.water_sm3 / (coalesce(p.oil_sm3, 0) + coalesce(p.water_sm3, 0)) end as water_cut_fraction
from {{ source('volve', 'PRODUCTION_MONTHLY') }} p
