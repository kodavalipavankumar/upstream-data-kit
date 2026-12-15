"""Characterize how the rig TXT exports differ from the workbooks.
"""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from paths import OUTPUT, PARQUET, RESULTS, SRC, TMP  # noqa: E402,F401

import os, sys
from collections import Counter
from oilgas.common import load_config, long_path
from oilgas.parsers_xlsx import read_rig_workbook, _read_txt_export
cfg = load_config()
class C:
    def issue(self, *a, **k): pass
def rig(rel):
    g = read_rig_workbook(long_path(os.path.join(cfg['source_root'], rel)), C(), rel); next(g); return {ts: v for _r, ts, _x, v in g}
rel = "RigData/2023_08_04/Data/UT_WR 313 H003_Time Data_08042023"
x = rig(rel + ".xlsx"); t, _ = _read_txt_export(long_path(os.path.join(cfg['source_root'], rel + ".txt")))
for col in ('cement_unit_flow_gpm', 'wireline_hook_depth_ft', 'wireline_speed_ft_h', 'wireline_tension_lbm'):
    k = [ts for ts in x if ts in t]; dif = [ts for ts in k if (x[ts][col] is None) != (t[ts][col] is None) or (x[ts][col] is not None and abs(x[ts][col] - t[ts][col]) > 1e-6)]
    pairs = Counter(((x[ts][col] is None), (t[ts][col] is None)) for ts in dif)
    mags = sorted(abs(x[ts][col] - t[ts][col]) for ts in dif if x[ts][col] is not None and t[ts][col] is not None)
    print(col, 'different', len(dif), 'of', len(k), '(xlsx null, txt null):', pairs.most_common(), 'abs diff median/max', mags[len(mags)//2] if mags else None, mags[-1] if mags else None, 'sample', [(x[ts][col], t[ts][col]) for ts in dif[:3]])
