"""Investigate the survey workbook that produced no rows, and find daily report sections the parser did not map.
"""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from paths import OUTPUT, PARQUET, RESULTS, SRC, TMP  # noqa: E402,F401

import os, glob, collections
from lxml import etree
import openpyxl, xlrd
ROOT = SRC
F = ROOT + r"\HFTS2_FieldData\inputs\field_data"
ps = [p for p in glob.glob(glob.escape(F) + r"\well_*\*\*\*.xls*") + glob.glob(glob.escape(F) + r"\well_*\*\*\*\*.xls*") if 'well_logs' in p or 'well_data' in p]
seen = set()
for p in sorted(ps):
    if os.path.basename(p) in seen: continue
    seen.add(os.path.basename(p)); print("\n--", os.path.relpath(p, F)[:90])
    if p.lower().endswith('.xls'):
        wb = xlrd.open_workbook(p, logfile=open(os.devnull, 'w')); sh = wb.sheet_by_index(0)
        rows = [sh.row_values(i) for i in range(sh.nrows)]
    else:
        wb = openpyxl.load_workbook(p, read_only=True, data_only=True); ws = wb.worksheets[0]; rows = [list(r) for r in ws.iter_rows(values_only=True)]; wb.close()
    # first row with several numeric cells, and the 4 rows before it
    first = next((i for i, r in enumerate(rows) if sum(isinstance(c, (int, float)) for c in r) >= 3), None)
    print(" nrows", len(rows), "first numeric row", first)
    for i in range(max(0, (first or 3) - 4), min(len(rows), (first or 3) + 2)):
        print("  ", i, [(str(c)[:16]) for c in rows[i] if c not in (None, '')][:14])
X = ROOT + r"\Volve\Volve_Well_technical_data\Well_technical_data\Daily Drilling Report - XML Version"
NS = '{http://www.witsml.org/schemas/1series}'
known = {'nameWell','nameWellbore','name','dTimStart','dTimEnd','versionKind','createDate','wellAlias','wellboreAlias','wellboreInfo','statusInfo','activity','fluid','surveyStation','porePressure','equipFailureInfo','bitRecord','casing_liner_tubing','gasReadingInfo','lithShowInfo','stratInfo','perfInfo','coreInfo','logInfo'}
un = collections.Counter(); sub = collections.defaultdict(collections.Counter); ex = {}
for f in os.listdir(X):
    r = etree.parse(os.path.join(X, f)).getroot().find(NS + 'drillReport')
    for c in r:
        if not isinstance(c.tag, str): continue
        t = c.tag.replace(NS, '')
        if t not in known:
            un[t] += 1
            for s in c:
                if isinstance(s.tag, str): sub[t][s.tag.replace(NS, '') + (' [uom]' if s.get('uom') else '')] += 1
print("\nunmapped DDR sections", un.most_common()); print({k: dict(v) for k, v in sub.items()})
