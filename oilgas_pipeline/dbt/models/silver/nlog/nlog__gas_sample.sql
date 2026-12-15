-- One row per NLOG gas sample with the main species as columns (pivoted from GAS_COMPOSITION_VALUE).
-- species_total sums only single-compound values (component_kind = species), so group totals, isotope ratios and
-- gas properties are not double counted. The unit is not stated; the totals are consistent with mole percent.
with v as (
    select source_rel_path, source_record_no,
           sum(case when component_kind = 'species' then value end) as species_total,
           max(case when component = 'METHANE' then value end) as methane,
           max(case when component = 'ETHANE' then value end) as ethane,
           max(case when component = 'PROPANE' then value end) as propane,
           max(case when component = 'CO2' then value end) as co2,
           max(case when component = 'N2' then value end) as n2,
           max(case when component = 'H2S' then value end) as h2s,
           count_if(component_kind = 'species') as species_reported,
           count_if(component_kind = 'group_total') as group_totals_reported
    from {{ source('nlog', 'GAS_COMPOSITION_VALUE') }}
    group by source_rel_path, source_record_no
)
select
    'NLOG:' || s.uwi as well_key,
    s.sample_nr, s.uwi, s.short_nm, s.formation, s.upper_depth, s.lower_depth, s.sample_type, s.analysis_type, s.gas_comp_type,
    s.owner, s.laboratory, s.sampling_date, s.analysis_date,
    v.species_reported, v.group_totals_reported, v.species_total, v.methane, v.ethane, v.propane, v.co2, v.n2, v.h2s,
    s.source_rel_path, s.source_record_no
from {{ source('nlog', 'GAS_COMPOSITION_SAMPLE') }} s
left join v on v.source_rel_path = s.source_rel_path and v.source_record_no = s.source_record_no
