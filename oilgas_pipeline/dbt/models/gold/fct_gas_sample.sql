-- One row per NLOG gas sample with the main species as columns; see species_total for the check on the sum.
select * from {{ ref('nlog__gas_sample') }}
