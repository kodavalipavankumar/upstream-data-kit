"""Remaining profiling: WITSML well and wellbore objects, the DAS depth table, survey workbook layouts, NLOG CSV versus TXT, and FracFocus key uniqueness.

Found: the NLOG TXT differs from the CSV in two values; DisclosureId is unique; 10,718 API numbers have more than one disclosure.
"""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from paths import OUTPUT, PARQUET, RESULTS, SRC, TMP  # noqa: E402,F401

import os, collections, csv, glob, hashlib, sys
from lxml import etree
import openpyxl, xlrd
ROOT = SRC
W = ROOT + r"\Volve\Volve_WITSML_Drilling\WITSML Realtime drilling data"
F = ROOT + r"\HFTS2_FieldData\inputs\field_data"

def outline(p, depth=3):
    t = etree.parse(p, etree.XMLParser(huge_tree=True))
    def rec(e, d, ind):
        tag = etree.QName(e).localname
        if tag in ('commonData','customData'): return
        attr = dict(list(e.attrib.items())[:4]); tx = (e.text or '').strip()[:50]
        print('  ' * ind + tag, attr or '', repr(tx) if tx else '')
        if d <= 0: return
        seen = collections.Counter()
        for c in e:
            if not isinstance(c.tag, str): continue
            n = etree.QName(c).localname; seen[n] += 1
            if seen[n] <= 1: rec(c, d - 1, ind + 1)
        if any(v > 1 for v in seen.values()): print('  ' * (ind + 1) + '[counts]', {k: v for k, v in seen.items() if v > 1})
    rec(t.getroot(), depth, 0)
d1 = W + r"\Norway-Statoil-NO 15_$47$_9-F-1 C"
for name, p in [('wellInfo', glob.glob(glob.escape(d1) + r"\_wellInfo\*.xml")[0]), ('wellboreInfo', glob.glob(glob.escape(d1) + r"\1\_wellboreInfo\*.xml")[0]), ('bhaRun', glob.glob(glob.escape(d1) + r"\1\bhaRun\*.xml")[0]), ('tubular', glob.glob(glob.escape(d1) + r"\2\tubular\*.xml")[0]), ('wbGeometry', glob.glob(glob.escape(W) + r"\Norway-Statoil-NO 15_$47$_9-F-4\1\wbGeometry\*.xml")[0]), ('mudLog', glob.glob(glob.escape(d1) + r"\1\mudLog\*.xml")[0])]:
    print('\n==', name); outline(p, 3)
print('\n== IServerManager file (top level xml)')
tops = [f for f in os.listdir(W) if f.lower().endswith('.xml')]; print(tops, [os.path.getsize(os.path.join(W, f)) for f in tops])
with open(os.path.join(W, tops[0]), 'rb') as f: print(f.read(500))

print('\n== DAS depth table')
p = F + r"\fiber\Anadarko_B1H_(B3H)_CWC\ChannelDepths\All_DAS_fibre_depth_table.csvh"
with open(p, 'rb') as f: raw = f.read()
lines = raw.decode('latin-1').replace('\r','').split('\n'); print(len(lines)); print('\n'.join(l[:200] for l in lines[:40]))
print('...'); print('\n'.join(l[:200] for l in lines[-4:]))
print('\n== Fibres.xml head');
with open(F + r"\fiber\Anadarko_B2H_(B4H)_CWC\Well\Fibres.xml", 'rb') as f: print(f.read(1500).decode('latin-1'))

print('\n== Workbook layouts')
def xshow(p, n=9, c=14):
    print('--', os.path.relpath(p, F)[:100])
    if p.lower().endswith('.xls'):
        wb = xlrd.open_workbook(p, on_demand=True)
        for s in wb.sheet_names()[:6]:
            sh = wb.sheet_by_name(s); print(' [%s] %dx%d' % (s, sh.nrows, sh.ncols))
            for i in range(min(n, sh.nrows)): print('   ', i, [str(v)[:22] for v in sh.row_values(i)[:c]])
        return
    wb = openpyxl.load_workbook(p, read_only=True, data_only=True)
    for ws in wb.worksheets[:6]:
        print(' [%s] %s %s' % (ws.title, ws.calculate_dimension(), ws.sheet_state))
        for i, r in enumerate(ws.iter_rows(values_only=True)):
            if i >= n: break
            print('   ', i, [str(v)[:22] if v is not None else None for v in r[:c]])
    wb.close()
for p in [F + r"\fracture_maps\HFTS-2 B3H Fracture Map from B1H_OptaSense_final.xlsx",
          F + r"\well_logs\B1H\Directional Survey\42301331820000_DS_20170529_0F_19110F_Final.xls",
          F + r"\well_logs\B2H\Directional Survey\42301335800000_DS_Finalized.xlsx",
          F + r"\well_logs\B5PH\Deviation Survey\FINAL Processed_42301341440000_DS_FINAL.xlsx",
          F + r"\well_logs\B5PH\Deviation Survey\Boxwood 55-1-12 Unit 5PH - Final Gyro Survey (0-12148).xlsx",
          F + r"\well_logs\B6S\Deviation Survey\Gyrodata Surveys Boxwood 55-1-12 Unit 6S1.xlsm"]:
    xshow(p, 7, 12)
print('\n== B2H.txt'); print(open(F + r"\well_logs\B2H\B2H.txt", encoding='latin-1').read()[:1300])
R = ROOT + r"\RigData"
xshow2 = lambda p: xshow(p, 6, 10)
xshow2(R + r"\2023_08_12\Data\Q4000 DPO report 12 Aug. 2023 .xlsx")
xshow2(R + r"\2023_08_03\Data\2023_8_3_test_Data_file_prepared_for_UT Hydrate_Coring_WR_313_H003.xlsm")

print('\n== NLOG csv vs txt')
N = ROOT + r"\NLOG"
a, b = N + r"\nlog_dirstelsel_20260923.csv", N + r"\nlog_dirstelsel_20260923.txt"
tbl = bytes.maketrans(b'\t', b';'); same = True; off = 0; diffs = 0; firstdiff = None; h1 = hashlib.sha256(); h2 = hashlib.sha256()
with open(a, 'rb') as fa, open(b, 'rb') as fb:
    while True:
        ca = fa.read(1 << 20); cb = fb.read(1 << 20)
        if not ca and not cb: break
        h1.update(ca); h2.update(cb)
        tb = cb.translate(tbl)
        if ca != tb:
            for i, (x, y) in enumerate(zip(ca, tb)):
                if x != y:
                    diffs += 1
                    if firstdiff is None: firstdiff = (off + i, ca[max(0, i - 40):i + 40], cb[max(0, i - 40):i + 40])
        off += len(ca)
print('bytes', off, 'sha equal', h1.hexdigest() == h2.hexdigest(), 'bytes differing after tab->semicolon', diffs, 'first', firstdiff)
for fn in sorted(os.listdir(N)):
    if fn.endswith('.csv'):
        c = 0; bad = 0
        try:
            with open(os.path.join(N, fn), 'rb') as f:
                for line in f:
                    line.decode('utf-8')
                    c += 1
        except UnicodeDecodeError as e: bad = (c, str(e)[:60])
        print(fn, 'lines', c, 'utf8 failure at', bad)

print('\n== FracFocus scan of DisclosureList and a registry file')
FF = ROOT + r"\FracFocusCSV"
for fn in ('DisclosureList_1.csv', 'WaterSource_1.csv'):
    with open(os.path.join(FF, fn), encoding='utf-8', newline='') as f:
        r = csv.DictReader(f); ids = set(); n = 0; dup = 0; api = collections.Counter(); ver = collections.Counter(); proj = collections.Counter(); keyid = 'DisclosureId' if 'List' in fn else 'WaterSourceId'; lens = collections.Counter()
        for row in r:
            n += 1; i = row[keyid]
            if i in ids: dup += 1
            ids.add(i)
            lens[len(row.get('APINumber',''))] += 1
            if 'FFVersion' in row: ver[row['FFVersion']] += 1; proj[row['Projection']] += 1
            api[row.get('APINumber')] += 1
    print(fn, 'rows', n, 'dup key', dup, 'distinct API', len(api), 'API with >1 row', sum(1 for v in api.values() if v > 1), 'API lengths', lens.most_common(5), 'FFVersion', ver.most_common(), 'Projection', proj.most_common(6))
