-- One row per measured curve per WITSML log file, with the log's wellbore and index kind. The index curve
-- itself (time or depth) is left out, because it is the row index, not a measurement.
select
    c.part_id,
    c.log_key,
    p.wellbore_norm,
    p.index_kind,
    c.mnemonic,
    coalesce(c.unit_list_value, c.unit_curve_info) as unit,
    c.canonical_channel,
    c.curve_description,
    c.n_values,
    c.value_min,
    c.value_max
from {{ source('volve', 'WITSML_LOG_CURVE') }} c
join {{ source('volve', 'WITSML_LOG_PART') }} p on p.part_id = c.part_id
where upper(c.mnemonic) <> upper(coalesce(p.index_curve, ''))
