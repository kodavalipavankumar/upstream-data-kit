-- One row per Volve wellbore and day, as published in the daily production sheet. Volume units are not declared on
-- the daily sheet (the monthly sheet is Sm3); compare volumes within this table only.
select
    well_key, wellbore_norm, prod_date, npd_wellbore_code, npd_wellbore_name, npd_field_name, npd_facility_name,
    on_stream_hrs, avg_downhole_pressure, avg_downhole_temperature, avg_dp_tubing, avg_annulus_press,
    avg_choke_size_p, avg_choke_uom, avg_whp_p, avg_wht_p, dp_choke_size,
    bore_oil_vol as oil_vol, bore_gas_vol as gas_vol, bore_wat_vol as water_vol, bore_wi_vol as water_injected_vol,
    flow_kind, well_type, source_rel_path, source_row
from {{ ref('volve__production_daily') }}
