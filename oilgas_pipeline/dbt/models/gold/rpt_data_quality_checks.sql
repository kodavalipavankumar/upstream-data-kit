-- One row per data quality check across all datasets: rows flagged, rows checked and how the pipeline handled them.
-- Computed from bronze (table_name is the bronze SCHEMA.TABLE), plus one row per issue code the parsers logged.
-- Read it before trusting an aggregate over a flagged column.
select 'VOLVE' as dataset, 'drilling_' || canonical_channel || '_outside_physical_range' as check_name,
       'VOLVE.WITSML_DRILLING_TIME, VOLVE.WITSML_DRILLING_DEPTH' as table_name, sum(n_norm_out_of_range) as rows_flagged,
       cast(null as bigint) as rows_checked,
       'Converted value outside the channel limits: NULL in ' || canonical_channel || '_norm, raw value kept.' as handling
from {{ source('volve', 'WITSML_LOG_CHANNEL_MAP') }} group by canonical_channel having sum(n_norm_out_of_range) > 0
union all
select 'VOLVE', 'trajectory_angles_published_in_radians', 'VOLVE.WITSML_TRAJECTORY_STATION', count_if(incl_uom = 'rad' or azi_uom = 'rad'), count(*),
       'Converted in incl_deg and azi_deg; incl and azi stay as published.'
from {{ source('volve', 'WITSML_TRAJECTORY_STATION') }}
union all
select 'VOLVE', 'ddr_fluid_density_above_3_g_cm3', 'VOLVE.DDR_FLUID', count_if(density > 3 and density_uom = 'g/cm3'), count(density),
       'Flag only. Labelled g/cm3 but physically impossible; the real unit is not stated, so no conversion is applied.'
from {{ source('volve', 'DDR_FLUID') }}
union all
select 'VOLVE', 'ddr_report_tvd_greater_than_md', 'VOLVE.DDR_REPORT', count_if(tvd > md), count(tvd),
       'Flag only. True vertical depth cannot exceed measured depth; values kept as reported.'
from {{ source('volve', 'DDR_REPORT') }}
union all
select 'VOLVE', 'ddr_activity_hours_differ_from_report_period', 'VOLVE.DDR_ACTIVITY',
       count_if(abs(a.h - datediff('second', r.report_period_start_utc, r.report_period_end_utc) / 3600.0) > 0.01), count(*),
       'Flag only. Activity intervals do not add up to the report period (gaps or overlaps in the report).'
from (select report_id, sum(datediff('second', dtim_start_utc, dtim_end_utc)) / 3600.0 as h
      from {{ source('volve', 'DDR_ACTIVITY') }} group by report_id) a
join {{ source('volve', 'DDR_REPORT') }} r on r.report_id = a.report_id
union all
select 'VOLVE', 'witsml_wellbore_extra_feed_records', 'VOLVE.WITSML_WELLBORE', count(*) - count(distinct wellbore_norm), count(*),
       'Expected: two WITSML feeds exported the same wellbores. MART.DIM_WELL has one row per wellbore.'
from {{ source('volve', 'WITSML_WELLBORE') }}
union all
select 'VOLVE', 'ddr_reports_without_witsml_wellbore', 'VOLVE.DDR_REPORT', count_if(w.wellbore_norm is null), count(*),
       'Expected for wellbores that predate the WITSML feeds; MART.DIM_WELL lists them.'
from {{ source('volve', 'DDR_REPORT') }} r
left join (select distinct wellbore_norm from {{ source('volve', 'WITSML_WELLBORE') }}) w on w.wellbore_norm = r.wellbore_norm
union all
select 'FRACFOCUS', 'job_date_in_future', 'FRACFOCUS.DISCLOSURE', count_if(date_quality = 'future_date'), count(*),
       'date_quality = future_date in MART.FCT_FRAC_JOB; filter date_quality = ''ok'' for trends.'
from {{ ref('fracfocus__disclosure') }}
union all
select 'FRACFOCUS', 'job_end_before_start', 'FRACFOCUS.DISCLOSURE', count_if(job_end_date < job_start_date), count(*),
       'date_quality = end_before_start in MART.FCT_FRAC_JOB; filter date_quality = ''ok'' for trends.'
from {{ ref('fracfocus__disclosure') }}
union all
select 'FRACFOCUS', 'tvd_zero_or_negative', 'FRACFOCUS.DISCLOSURE', count_if(tvd_unit_unresolved <= 0), count(tvd_unit_unresolved),
       'Flag only; the TVD unit is not declared.'
from {{ ref('fracfocus__disclosure') }}
union all
select 'FRACFOCUS', 'tvd_above_40000', 'FRACFOCUS.DISCLOSURE', count_if(tvd_unit_unresolved > 40000), count(tvd_unit_unresolved),
       'Flag only; the TVD unit is not declared.'
from {{ ref('fracfocus__disclosure') }}
union all
select 'FRACFOCUS', 'disclosures_sharing_well_and_start_date', 'FRACFOCUS.DISCLOSURE', count_if(disclosures_same_well_start > 1), count(*),
       'Several disclosures for one well and start date; none is marked authoritative. Count wells with COUNT(DISTINCT well_key).'
from {{ ref('fracfocus__disclosure') }}
union all
select 'FRACFOCUS', 'ffv1_disclosures_without_percentages', 'FRACFOCUS.DISCLOSURE', count_if(ff_version = '1'), count(*),
       'Expected: FracFocus 1.0 filings carry no ingredient percentages.'
from {{ ref('fracfocus__disclosure') }}
union all
select 'NLOG', 'grain_density_outside_1_5_to_3_5', 'NLOG.POROPERM', count_if(grain_density < 1.5 or grain_density > 3.5), count(grain_density),
       'Flag only; values kept as published.'
from {{ source('nlog', 'POROPERM') }}
union all
select 'NLOG', 'stratigraphy_bottom_above_top', 'NLOG.STRATIGRAPHY', count_if(bottom_ah < top_ah), count(*),
       'Flag only; values kept as published.'
from {{ source('nlog', 'STRATIGRAPHY') }}
union all
select 'NLOG', 'survey_azimuth_outside_0_360', 'NLOG.DIRECTIONAL_SURVEY', count_if(azimuth < 0 or azimuth > 360), count(azimuth),
       'Flag only; values kept as published.'
from {{ source('nlog', 'DIRECTIONAL_SURVEY') }}
union all
select 'NLOG', 'survey_duplicate_stations', 'NLOG.DIRECTIONAL_SURVEY', count(*), cast(null as bigint),
       'Flag only. Station keys (uwi, wellbore, stelsel, ah_depth) that occur more than once.'
from (select uwi from {{ source('nlog', 'DIRECTIONAL_SURVEY') }} group by uwi, wellbore, stelsel, ah_depth having count(*) > 1) x
union all
select 'NLOG', 'gas_species_total_outside_95_to_105', 'NLOG.GAS_COMPOSITION_VALUE', count_if(species_total < 95 or species_total > 105), count(species_total),
       'Flag only. Sum of single-compound values per sample; see MART.FCT_GAS_SAMPLE.'
from {{ ref('nlog__gas_sample') }}
union all
select 'RIG_OPERATIONS', 'negative_standpipe_pressure', 'RIG_OPERATIONS.RIG_TELEMETRY', count_if(standpipe_pressure_psi < 0), count(standpipe_pressure_psi),
       'Flag only. Mostly small negative gauge offsets; the zero point is not corrected.'
from {{ source('rig_operations', 'RIG_TELEMETRY') }}
union all
select 'RIG_OPERATIONS', 'duplicate_timestamps', 'RIG_OPERATIONS.RIG_TELEMETRY', count(*), cast(null as bigint),
       'Removed in silver: a day-boundary row present in two daily workbooks is kept once, from the workbook of its own day.'
from (select hole from {{ source('rig_operations', 'RIG_TELEMETRY') }} where ts_local is not null group by hole, ts_local having count(*) > 1) x
union all
select 'HFTS2', 'fiber_samples_without_depth', 'HFTS2.FIBER_PHASE_SAMPLE', count_if(depth_m_kb is null), count(*),
       'Expected: only the B1H fiber has a published channel depth table.'
from {{ source('hfts2', 'FIBER_PHASE_SAMPLE') }}
union all
select 'PIPELINE', code, 'CONTROL.DATA_QUALITY_ISSUE', sum(occurrence_count), cast(null as bigint),
       'Logged by the parser with severity ' || max(severity) || '; details and raw excerpts in OILGAS_BRONZE.CONTROL.DATA_QUALITY_ISSUE.'
from {{ source('control', 'DATA_QUALITY_ISSUE') }} group by code
