"""Look inside the text-valued curves, the unmapped DDR field, the F-15 wellbore names and the 08-26 rig differences.
"""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from paths import OUTPUT, PARQUET, RESULTS, SRC, TMP  # noqa: E402,F401

import sys, os, re
from oilgas.common import load_config, long_path
from oilgas.parsers_xlsx import read_rig_workbook, _read_txt_export
import validate
cfg = load_config(); c = validate.open_duckdb(cfg)
def q(title, s, n=20):
    print("\n##", title)
    try:
        r = c.execute(s); cols = [d[0] for d in r.description]; rows = r.fetchmany(n)
        print(' | '.join(cols))
        for x in rows: print(' | '.join((f"{v:,.3f}" if isinstance(v, float) else str(v))[:110] if v is not None else '∅' for v in x))
    except Exception as e: print("ERR", str(e)[:400])
V = "OILGAS_BRONZE.VOLVE."; I = "OILGAS_BRONZE.CONTROL.DATA_QUALITY_ISSUE"
for tbl in ('WITSML_CURVE_VALUE_TIME', 'WITSML_CURVE_VALUE_DEPTH'):
    q("non numeric tokens " + tbl, f"select mnemonic, value_text, count(*) n from {V}{tbl} where mnemonic in ('ABDCX','FABDCX','ARLLALLX','ARLLPHLX','STPP_RT') and value_text is not null and try_cast(value_text as double) is null group by 1,2 order by 3 desc", 8)
    q("share numeric " + tbl, f"select mnemonic, count(*) n, sum(case when try_cast(value_text as double) is null then 1 else 0 end) non_numeric from {V}{tbl} where mnemonic in ('ABDCX','FABDCX','ARLLALLX','ARLLPHLX','STPP_RT') and value_text is not null group by 1", 8)
q("ddr unmapped field", f"select location, source_rel_path, message from {I} where code='ddr_unmapped_field'")
q("rig unmapped col", f"select location, source_rel_path from {I} where code='rig_unmapped_column'")
q("F-15 names in DDR", f"select wellbore_norm, name_wellbore, npd_wellbore_code_alias, npd_wellbore_number_alias, min(report_date), max(report_date), count(*) from {V}DDR_REPORT where wellbore_norm like '15/9-F-15%' group by all order by 1")
q("F-15 names in WITSML", f"select wellbore_norm, name_wellbore, uid_wellbore, min(index_time_first_utc), max(index_time_last_utc), sum(n_rows) from {V}WITSML_LOG_PART where wellbore_norm like '15/9-F-15%' group by all order by 1")
q("F-15 wellbores objects", f"select name, parent_wellbore, status_wellbore, purpose_wellbore, type_wellbore, dtim_kickoff_utc, folder_name from {V}WITSML_WELLBORE where wellbore_norm like '15/9-F-15%' order by 1")
print("\n## 63 header-only files: any data tags?")
rels = [r[0] for r in c.execute(f"select distinct source_rel_path from {I} where code='witsml_no_mnemonics'").fetchall()]
withdata = 0; tags = {}
for rel in rels:
    b = open(long_path(os.path.join(cfg['source_root'], rel)), 'rb').read()
    withdata += b.count(b'<data>') > 0
    t = tuple(sorted(set(re.findall(rb'<(logData|logCurveInfo|mnemonicList|startDateTimeIndex|startIndex)\b', b))))
    tags[t] = tags.get(t, 0) + 1
print(len(rels), "files; with <data>:", withdata, tags)
class C:
    def issue(self, *a, **k): pass
def rig(rel):
    g = read_rig_workbook(long_path(os.path.join(cfg['source_root'], rel)), C(), rel); next(g); return {ts: v for _r, ts, _x, v in g}
d = "RigData/2023_08_26/Data/UT_WR 313 H002_Time Data_08262023.xlsx"
pl = q2 = c.execute("select companion_rel_path from OILGAS_BRONZE.RIG_OPERATIONS.WORKBOOK_COMPARISON where report_day='2023-08-26'").fetchone()[0]
a, b = rig(d), rig(pl)
from collections import Counter
print("\n## 08-26 Data vs Plots: per-column non-null counts, differences")
for col in ('wireline_hook_depth_ft', 'wireline_speed_ft_h', 'wireline_tension_lbm'):
    k = [t for t in a if t in b]
    print(col, 'data non-null', sum(a[t][col] is not None for t in k), 'plots non-null', sum(b[t][col] is not None for t in k), 'sample', [(a[t][col], b[t][col]) for t in k[40000:40003]])
print("\n## TXT 08-04 vs xlsx differences")
rel = "RigData/2023_08_04/Data/UT_WR 313 H003_Time Data_08042023"
x = rig(rel + ".xlsx"); t, _ = _read_txt_export(long_path(os.path.join(cfg['source_root'], rel + ".txt")))
for col in ('cement_unit_flow_gpm', 'wireline_hook_depth_ft', 'wireline_tension_lbm'):
    k = [ts for ts in x if ts in t]; dif = [ts for ts in k if (x[ts][col] is None) != (t[ts][col] is None) or (x[ts][col] is not None and abs(x[ts][col] - t[ts][col]) > 1e-6)]
    pairs = Counter(((x[ts][col] is None), (t[ts][col] is None)) for ts in dif)
    print(col, 'different', len(dif), '(xlsx null, txt null):', pairs.most_common(), 'sample', [(x[ts][col], t[ts][col]) for ts in dif[:4]])
print(open(long_path(os.path.join(cfg['source_root'], rel + ".txt"))).readline()[:600])
