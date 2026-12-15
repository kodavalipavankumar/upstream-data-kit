-- One row per log curve kind: dataset x mnemonic x unit x index kind, with the published description and how many
-- logs, wells and values carry it. Use it to find the mnemonic for a measurement. canonical_channel is set only for
-- the Volve drilling channels that the pipeline normalizes.
select
    'volve' as source_dataset, mnemonic, unit, index_kind,
    max(canonical_channel) as canonical_channel, max(curve_description) as curve_description,
    count(distinct curve_description) as distinct_descriptions,
    count(distinct log_key) as logs, count(distinct wellbore_norm) as wells,
    sum(n_values) as n_values, min(value_min) as value_min, max(value_max) as value_max
from {{ ref('volve__log_curve') }}
group by mnemonic, unit, index_kind
union all
select
    'hfts2', mnemonic, unit, index_kind,
    cast(null as varchar), max(curve_description), count(distinct curve_description),
    count(distinct las_file_id), count(distinct well_id),
    sum(n_values), min(value_min), max(value_max)
from {{ ref('hfts2__las_curve') }}
group by mnemonic, unit, index_kind
