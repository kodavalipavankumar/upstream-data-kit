-- One row per NLOG stratigraphic unit code that core plugs are assigned to.
select strat_unit_cd, max(strat_unit_nm) as strat_unit_nm
from {{ ref('nlog__poroperm') }}
where strat_unit_cd is not null
group by strat_unit_cd
