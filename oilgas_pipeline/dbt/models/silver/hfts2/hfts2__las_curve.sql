-- One row per LAS curve per file, with the file's well, header and index. Units are as published.
-- index_kind: every HFTS-2 LAS file is depth-indexed (ft) except the one indexed by sample ID.
select
    f.las_file_id,
    f.well_id,
    f.file_name,
    f.las_version,
    f.service_company,
    f.log_date,
    f.index_mnemonic,
    f.index_unit,
    case when upper(f.index_mnemonic) = 'ID' then 'sample_id' else 'depth' end as index_kind,
    f.start_index,
    f.stop_index,
    f.is_revised,
    c.position,
    c.mnemonic,
    c.unit,
    c.api_code,
    c.description as curve_description,
    c.n_values,
    c.value_min,
    c.value_max,
    f.source_rel_path
from {{ source('hfts2', 'LAS_CURVE') }} c
join {{ source('hfts2', 'LAS_FILE') }} f on f.las_file_id = c.las_file_id
