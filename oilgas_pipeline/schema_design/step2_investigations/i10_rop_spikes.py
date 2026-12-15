"""Compare each well's ROP channel with ROP implied by depth gained; found sensor spikes that distort averages.
"""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from paths import OUTPUT, PARQUET, RESULTS, SRC, TMP  # noqa: E402,F401

import duckdb
R = PARQUET
c = duckdb.connect(); c.execute("SET memory_limit='1500MB'; SET threads=3; SET preserve_insertion_order=false; SET temp_directory='" + TMP + "'")
def q(title, s, n=25):
    print("\n##", title); r = c.execute(s); cols = [d[0] for d in r.description]; print(' | '.join(cols))
    for x in r.fetchmany(n): print(' | '.join((f"{v:,.2f}" if isinstance(v, float) else str(v))[:60] if v is not None else '∅' for v in x))
T = f"read_parquet('{R}/VOLVE/WITSML_DRILLING_TIME/*.parquet')"; M = f"read_parquet('{R}/VOLVE/WITSML_LOG_CHANNEL_MAP/*.parquet')"
q("F-12 by log and ROP source", f"""
select d.log_name, m.source_mnemonic, m.source_unit, m.conversion_factor, count(*) n,
 count(case when rop_norm>0 and wob_norm>0 and abs(hole_depth_norm-bit_depth_norm)<1 then 1 end) on_bottom,
 median(case when rop_norm>0 and wob_norm>0 and abs(hole_depth_norm-bit_depth_norm)<1 then rop_raw end) med_raw,
 median(case when rop_norm>0 and wob_norm>0 and abs(hole_depth_norm-bit_depth_norm)<1 then rop_norm end) med_norm,
 avg(case when rop_norm>0 and wob_norm>0 and abs(hole_depth_norm-bit_depth_norm)<1 then rop_norm end) avg_norm,
 max(rop_norm) max_norm
from {T} d join (select distinct part_id, source_mnemonic, source_unit, conversion_factor from {M} where canonical_channel='rop') m using(part_id)
where d.wellbore_norm='15/9-F-12' group by all order by n desc""", 14)
q("implied ROP from depth gain, top wellbores", f"""
with base as (select wellbore_norm, log_key, cast(index_time_utc as date) d, index_time_utc t, hole_depth_norm h, rop_norm r, wob_norm w, bit_depth_norm b from {T} where hole_depth_norm is not null),
 steps as (select *, epoch(t) - lag(epoch(t)) over (partition by log_key order by t) dt from base),
 agg as (select wellbore_norm, log_key, d, max(h)-min(h) gained_m, sum(case when r>0 and w>0 and abs(h-b)<1 and dt between 0 and 120 then dt else 0 end)/3600.0 on_bottom_h, avg(case when r>0 and w>0 and abs(h-b)<1 then r end) avg_rop, count(case when r>0 and w>0 and abs(h-b)<1 then 1 end) n from steps group by all)
select wellbore_norm, count(*) log_days, sum(gained_m) gained_m, sum(on_bottom_h) on_bottom_h, sum(gained_m)/nullif(sum(on_bottom_h),0) implied_rop_m_h, sum(avg_rop*n)/nullif(sum(n),0) channel_rop_m_h
from agg where n>=500 and gained_m>0 group by 1 order by channel_rop_m_h desc""", 12)
q("F-12 ROP percentiles on bottom", f"select quantile_cont(rop_norm,[0.5,0.9,0.99,0.999]) p, max(rop_norm), count(*) from {T} where wellbore_norm='15/9-F-12' and rop_norm>0 and wob_norm>0 and abs(hole_depth_norm-bit_depth_norm)<1")
