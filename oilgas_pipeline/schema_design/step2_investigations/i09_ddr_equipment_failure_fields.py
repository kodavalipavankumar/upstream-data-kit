"""Check the DDR equipment failure timing fields; found repair time always equals failure time and lost time is always 0.
"""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from paths import OUTPUT, PARQUET, RESULTS, SRC, TMP  # noqa: E402,F401

import duckdb
R = PARQUET
c = duckdb.connect(); c.execute("SET memory_limit='800MB'; SET threads=2;")
def q(title, s, n=12):
    print("\n##", title); r = c.execute(s); cols = [d[0] for d in r.description]; print(' | '.join(cols))
    for x in r.fetchmany(n): print(' | '.join((f"{v:,.2f}" if isinstance(v, float) else str(v))[:90] if v is not None else '∅' for v in x))
f = f"read_parquet('{R}/VOLVE/DDR_EQUIP_FAILURE/*.parquet')"
q("equip", f"select dtim_raw, dtim_repair_raw, etim_miss_production, etim_miss_production_uom, md, equip_class, left(description, 70) d from {f} limit 6")
q("equip stats", f"select count(*) n, count(dtim_repair_raw) repair, sum(case when dtim_repair_raw=dtim_raw then 1 else 0 end) same_as_failure, count(etim_miss_production) miss, min(etim_miss_production), max(etim_miss_production), any_value(etim_miss_production_uom) from {f}")
q("etim top", f"select etim_miss_production, etim_miss_production_uom, wellbore_norm, equip_class, left(description, 80) d, report_id from {f} order by etim_miss_production desc nulls last limit 5")
