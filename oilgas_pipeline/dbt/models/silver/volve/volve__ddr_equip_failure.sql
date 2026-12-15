-- One row per equipment failure in a daily report. Repair time and lost production are not kept:
-- in the source dTimRepair always equals dTim and eTimMissProduction is always 0.
select
    f.report_id,
    f.seq,
    f.wellbore_norm,
    'VOLVE:' || f.wellbore_norm as well_key,
    f.equip_class,
    f.dtim_utc as failure_utc,
    f.md,
    f.md_uom,
    f.description,
    f.source_rel_path
from {{ source('volve', 'DDR_EQUIP_FAILURE') }} f
