"""List the most common FracFocus supplier strings; found the placeholders Ingredient Container, Listed Above and Operator.
"""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from paths import OUTPUT, PARQUET, RESULTS, SRC, TMP  # noqa: E402,F401

import duckdb
R = PARQUET
c = duckdb.connect(); c.execute("SET memory_limit='800MB'; SET threads=2;")
def q(title, s, n=26):
    print("\n##", title); r = c.execute(s); cols = [d[0] for d in r.description]; print(' | '.join(cols))
    for x in r.fetchmany(n): print(' | '.join((f"{v:,.2f}" if isinstance(v, float) else str(v))[:70] if v is not None else '∅' for v in x))
reg = f"read_parquet('{R}/FRACFOCUS/REGISTRY_INGREDIENT/*.parquet')"
q("top supplier strings overall", f"select upper(trim(supplier)) s, count(*) n, count(distinct disclosure_id) d from {reg} group by 1 order by 2 desc", 26)
q("top ingredient placeholders", f"select upper(trim(cas_number)) s, count(*) n from {reg} group by 1 order by 2 desc", 8)
