-- One row per Volve wellbore and month, standard cubic metres (Sm3) from the sheet's unit row.
-- water_cut_fraction = water / (oil + water) by volume.
select
    well_key, wellbore_norm, wellbore_name, npd_code, prod_year, prod_month, month_start_date, on_stream_hrs,
    oil_sm3, gas_sm3, water_sm3, gi_sm3, wi_sm3, water_cut_fraction, source_rel_path, source_row
from {{ ref('volve__production_monthly') }}
