-- One row per water source reported on a disclosure. Only some disclosures report water sources.
select
    w.water_source_id,
    w.disclosure_id,
    w.description as water_source,
    w.percent_of_water,
    w.source_rel_path,
    w.source_record_no
from {{ source('fracfocus', 'WATER_SOURCE') }} w
