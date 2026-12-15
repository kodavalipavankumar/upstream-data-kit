"""After converting one task per parser, read the Parquet back and check values, units, timestamps and logged issues.
"""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from paths import OUTPUT, PARQUET, RESULTS, SRC, TMP  # noqa: E402,F401

import duckdb
R = PARQUET
c = duckdb.connect(); c.execute("SET memory_limit='1GB'; SET threads=2;")
def q(s, n=30):
    try:
        res = c.execute(s); cols = [d[0] for d in res.description]; rows = res.fetchmany(n)
        print(' | '.join(cols));
        for r in rows: print(' | '.join((str(x)[:70] if x is not None else '∅') for x in r))
    except Exception as e: print("ERR", str(e)[:300])
    print()
t = lambda s, n: f"read_parquet('{R}/{s}/{n}/*.parquet', union_by_name=true)"
print("ISSUES"); q(f"select severity, code, count(*) n, sum(occurrence_count) occ, any_value(message) m, any_value(raw_excerpt) ex from {t('CONTROL','DATA_QUALITY_ISSUE')} group by 1,2 order by 1,3 desc", 40)
print("LOG PART"); q(f"select wellbore_norm, name_wellbore, log_name, service_company, index_kind, index_curve, n_rows, n_rows_rejected, n_mnemonics, n_index_out_of_order, non_utc_offset_values, is_drilling_log, index_time_first_utc, index_uom from {t('VOLVE','WITSML_LOG_PART')} limit 8")
print("CHANNEL MAP"); q(f"select canonical_channel, source_mnemonic, source_unit, normalized_unit, conversion_factor, unit_status, count(*) n from {t('VOLVE','WITSML_LOG_CHANNEL_MAP')} group by all order by 1,7 desc", 30)
print("TIME"); q(f"select count(*) n, min(index_time_utc), max(index_time_utc), avg(hookload_norm) hk_kn, avg(hookload_raw) hk_raw, any_value(hookload_raw_unit) u, avg(standpipe_pressure_norm) spp_kpa, avg(flow_in_norm) flow_lpm, avg(surface_rpm_norm) rpm, avg(rop_norm) rop, avg(torque_norm) tq, count(wob_norm) wobn from {t('VOLVE','WITSML_DRILLING_TIME')}")
print("LONG"); q(f"select count(*) n, count(distinct mnemonic) m, min(value), max(value), count(value_text) texts from {t('VOLVE','WITSML_CURVE_VALUE_TIME')}")
q(f"select mnemonic, count(*) n, min(value), max(value) from {t('VOLVE','WITSML_CURVE_VALUE_TIME')} where mnemonic in ('Depth','HKLD','PUMP','FLOWIN','ROP_AVG') group by 1")
print("CURVES"); q(f"select count(*) n, sum(case when units_agree then 0 else 1 end) unit_disagree, sum(n_undeclared_sentinel) sentinels, sum(n_text_values) texts from {t('VOLVE','WITSML_LOG_CURVE')}")
print("DDR"); q(f"select report_id, name_wellbore, wellbore_norm, npd_wellbore_number_alias, report_date, report_period_start_raw, report_period_start_utc, md, md_uom, drill_contractor, rig_name_npd, html_rel_path is not null h, pdf_rel_path is not null p, left(sum24_hr, 60) sum from {t('VOLVE','DDR_REPORT')} limit 3")
q(f"select phase, proprietary_code, state, state_detail_activity, count(*) n from {t('VOLVE','DDR_ACTIVITY')} group by all order by n desc", 14)
print("PROD"); q(f"select prod_date, npd_wellbore_name, wellbore_norm, npd_facility_name, on_stream_hrs, bore_oil_vol, avg_choke_uom, source_row from {t('VOLVE','PRODUCTION_DAILY')} where bore_oil_vol>0 limit 3")
q(f"select * exclude (source_rel_path, load_task_id) from {t('VOLVE','PRODUCTION_MONTHLY')} limit 3")
q(f"select count(*) n, count(distinct prod_year||'-'||prod_month||wellbore_norm) d, min(prod_year), max(prod_year) from {t('VOLVE','PRODUCTION_MONTHLY')}")
print("RIG"); q(f"select count(*) n, min(ts_local), max(ts_local), min(hole), count(total_depth_ft) td, count(wob_driller_lbm) wob, min(standpipe_pressure_psi), max(standpipe_pressure_psi), any_value(source_sheet) from {t('RIG_OPERATIONS','RIG_TELEMETRY')}")
print("NLOG"); q(f"select * exclude(source_rel_path, load_task_id) from {t('NLOG','DIRECTIONAL_SURVEY')} limit 2")
print("LAS"); q(f"select file_name, las_version, delimiter, null_value, well_name, start_index, stop_index, index_unit, index_mnemonic, n_curves, n_rows, n_rows_rejected, api_number, well_id from {t('HFTS2','LAS_FILE')}")
q(f"select l.mnemonic, count(*) n, min(value), max(value), max(c.unit) u from {t('HFTS2','LAS_VALUE')} l join {t('HFTS2','LAS_CURVE')} c using (las_file_id, mnemonic) group by 1 limit 6")
print("FRAC"); q(f"select monitored_well, stage, stage_start_utc, top_perf, bottom_perf, frac_1, cluster_count, perf_count, other_columns_json from {t('HFTS2','FRACTURE_MAP')} order by 1,2 limit 3")
print("FIBER"); q(f"select fiber_well, treatment_well, measurement_start_utc, part_start_utc, n_loci, n_times, raw_data_unit, dimensions, depth_mapping_available from {t('HFTS2','FIBER_FILE')} limit 2")
q(f"select fiber_well, count(*) n, min(sample_time_utc), max(sample_time_utc), min(locus), max(locus), min(raw_count), max(raw_count), min(phase_rad), min(depth_m_kb), max(depth_m_kb) from {t('HFTS2','FIBER_PHASE_SAMPLE')} group by 1")
print("DOCS"); q(f"select file_name, doc_type, left(title, 50) t, title_source, report_date, n_locations, n_locations_with_text, n_locations_need_ocr, extraction_status, preferred_for_retrieval, ddr_report_id, wellbore_norm from {t('DOCUMENTS','DOCUMENT')} limit 6")
q(f"select location_type, page_number, location, chunk_index, n_chars, left(chunk_text, 90) from {t('DOCUMENTS','DOCUMENT_TEXT')} limit 4")
