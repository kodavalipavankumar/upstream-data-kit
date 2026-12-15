"""Follow up every informational validation result: header-only logs, text-valued curves, hookload units, repeated keys, unmatched wellbores, rig differences, document text.
"""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from paths import OUTPUT, PARQUET, RESULTS, SRC, TMP  # noqa: E402,F401

import sys
from oilgas.common import load_config
import validate
cfg = load_config(); c = validate.open_duckdb(cfg)
def q(title, s, n=20):
    print("\n##", title)
    try:
        r = c.execute(s); cols = [d[0] for d in r.description]; rows = r.fetchmany(n)
        print(' | '.join(cols))
        for x in rows: print(' | '.join((f"{v:,.3f}" if isinstance(v, float) else str(v))[:80] if v is not None else '∅' for v in x))
    except Exception as e: print("ERR", str(e)[:400])
V = "OILGAS_BRONZE.VOLVE."; I = "OILGAS_BRONZE.CONTROL.DATA_QUALITY_ISSUE"
q("issues error+warning", f"select severity, code, count(distinct source_rel_path) files, sum(occurrence_count) occ, any_value(message) from {I} where severity<>'info' group by 1,2 order by 1,4 desc", 30)
q("63 missing log parts", f"select code, count(distinct source_rel_path) files, any_value(message), any_value(source_rel_path) from {I} where code like 'witsml%' and severity='error' group by 1 order by 2 desc")
q("source files for witsml_logs with no part row", f"""select count(*) n, sum(size_bytes) b, min(size_bytes), max(size_bytes), any_value(rel_path) from OILGAS_BRONZE.CONTROL.SOURCE_FILE s where parser='witsml_logs' and not exists (select 1 from {V}WITSML_LOG_PART p where p.source_rel_path=s.rel_path)""")
q("status by parser", "select parser, status, count(*) from OILGAS_BRONZE.CONTROL.SOURCE_FILE where parser is not null group by 1,2 order by 1,2", 30)
q("text values by mnemonic", f"select mnemonic, type_log_data, count(*) files, sum(n_text_values) n, any_value(unit_list_value) from {V}WITSML_LOG_CURVE where n_text_values>0 group by 1,2 order by 4 desc", 14)
q("canonical curves that were text", f"select canonical_channel, mnemonic, count(*) files, sum(n_text_values) n from {V}WITSML_LOG_CURVE where n_text_values>0 and canonical_channel is not null group by 1,2 order by 4 desc", 12)
q("sample text values", f"select mnemonic, value_text, count(*) from {V}WITSML_CURVE_VALUE_TIME where value_text is not null group by 1,2 order by 3 desc", 12)
q("hookload by unit and wellbore", f"""select m.source_unit, d.wellbore_norm, d.log_name, count(*) n, median(d.hookload_norm) med_kn, median(d.hookload_raw) med_raw, quantile_cont(d.hookload_raw,0.99) p99_raw, max(d.hookload_raw) max_raw from {V}WITSML_DRILLING_TIME d join (select distinct part_id, source_unit from {V}WITSML_LOG_CHANNEL_MAP where canonical_channel='hookload') m using(part_id) where m.source_unit in ('tonne','t') and d.hookload_norm>50 group by all order by n desc""", 14)
q("same wellbore other units", f"""select m.source_unit, d.wellbore_norm, count(*) n, median(d.hookload_norm) med_kn from {V}WITSML_DRILLING_TIME d join (select distinct part_id, source_unit from {V}WITSML_LOG_CHANNEL_MAP where canonical_channel='hookload') m using(part_id) where d.wellbore_norm in (select distinct d2.wellbore_norm from {V}WITSML_DRILLING_TIME d2 join {V}WITSML_LOG_CHANNEL_MAP m2 using(part_id) where m2.canonical_channel='hookload' and m2.source_unit='tonne') and d.hookload_norm>50 group by all order by 2,1""", 20)
q("wob by unit", f"""select m.source_unit, count(*) n, median(d.wob_norm), quantile_cont(d.wob_norm,0.99) from {V}WITSML_DRILLING_TIME d join (select distinct part_id, source_unit from {V}WITSML_LOG_CHANNEL_MAP where canonical_channel='wob') m using(part_id) where d.wob_norm>1 group by 1 order by 2 desc""")
q("repeats: same part or different parts, same values?", f"""with k as (select log_key, index_time_utc, count(*) n, count(distinct part_id) parts, count(distinct hookload_raw) h, count(distinct standpipe_pressure_raw) s from {V}WITSML_DRILLING_TIME group by 1,2 having count(*)>1) select parts, max(n) max_n, count(*) keys, sum(case when h<=1 and s<=1 then 1 else 0 end) identical_hk_spp from k group by 1 order by 1""")
q("repeated keys per log", f"""with k as (select log_key, index_time_utc from {V}WITSML_DRILLING_TIME group by 1,2 having count(*)>1) select log_key, count(*) repeats from k group by 1 order by 2 desc""", 6)
q("junk wellbore names", f"""select p.name_wellbore, p.wellbore_norm, p.uid_wellbore, b.name as wellbore_object_name, b.wellbore_norm as object_norm, count(*) parts, sum(n_rows) n, any_value(p.log_name) from {V}WITSML_LOG_PART p left join (select distinct uid, name, wellbore_norm from {V}WITSML_WELLBORE) b on b.uid=p.uid_wellbore where p.wellbore_norm not in (select wellbore_norm from {V}DDR_REPORT) group by all order by n desc""")
q("all log names vs object names mismatch", f"""select count(*) parts, count(distinct p.uid_wellbore) bores, sum(case when p.wellbore_norm<>b.wellbore_norm then 1 else 0 end) differ, sum(case when b.uid is null then 1 else 0 end) no_object from {V}WITSML_LOG_PART p left join (select distinct uid, name, wellbore_norm from {V}WITSML_WELLBORE) b on b.uid=p.uid_wellbore""")
q("wellbore name differ samples", f"""select p.name_wellbore, b.name, count(*) parts from {V}WITSML_LOG_PART p join (select distinct uid, name, wellbore_norm from {V}WITSML_WELLBORE) b on b.uid=p.uid_wellbore where p.wellbore_norm<>b.wellbore_norm group by 1,2 order by 3 desc""", 12)
q("rig compare", "select report_day, companion_kind, n_rows_original, n_rows_companion, n_cells_compared, n_cells_different, columns_only_in_companion, columns_with_differences, verdict from OILGAS_BRONZE.RIG_OPERATIONS.WORKBOOK_COMPARISON where verdict<>'same_values' order by 1")
q("rig issues by code", f"select code, severity, count(*), sum(occurrence_count), any_value(location), any_value(message) from {I} where source_rel_path like 'RigData%' group by 1,2 order by 4 desc", 12)
q("doc counts", "select classification, count(*) from OILGAS_BRONZE.CONTROL.SOURCE_FILE where parser='documents' or classification='document' group by 1")
q("docs low-text pages", "select d.file_name, count(*) pages, sum(case when n<200 then 1 else 0 end) lt200, sum(case when n<40 then 1 else 0 end) lt40 from (select doc_id, page_number, sum(n_chars) n from OILGAS_BRONZE.DOCUMENTS.DOCUMENT_TEXT where location_type='page' group by 1,2) p join OILGAS_BRONZE.DOCUMENTS.DOCUMENT d using(doc_id) where d.file_name in ('Discovery_report.pdf','Volve PUD .pdf','WellOperations.pdf','DailyOperations.pdf') group by 1")
q("docs without text", "select doc_type, source_dataset, sum(n_locations - n_locations_with_text) empty_locations, count(*) from OILGAS_BRONZE.DOCUMENTS.DOCUMENT group by 1,2 order by 3 desc")
q("ddr: stuck/lost phrases", "select sum(case when lower(chunk_text) like '%lost circulation%' then 1 else 0 end) lc, sum(case when lower(chunk_text) like '%stuck%' then 1 else 0 end) stuck, sum(case when lower(chunk_text) like '%losses%' then 1 else 0 end) losses, count(*) from OILGAS_BRONZE.DOCUMENTS.DOCUMENT_TEXT where preferred_for_retrieval and rel_path like '%Daily Drilling%'")
