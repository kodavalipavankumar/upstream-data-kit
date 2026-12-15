"""Open the Volve production workbook and list what each UT-GOM2-2 rig day folder contains.

Questions: what sheets and header rows exist; which rig files are telemetry and which are companions?
Found: daily and monthly production sheets, a units row on the monthly sheet, and per-day Data folders with xlsx, txt, zip, pdf and msg files.
"""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from paths import OUTPUT, PARQUET, RESULTS, SRC, TMP  # noqa: E402,F401

import os, glob, hashlib, time
import openpyxl
ROOT = SRC

def sha(p):
    h = hashlib.sha256()
    with open(p, 'rb') as f:
        for b in iter(lambda: f.read(1 << 20), b''): h.update(b)
    return h.hexdigest()[:16]

def show(p, maxrows=8, maxcols=40):
    wb = openpyxl.load_workbook(p, read_only=True, data_only=True)
    print(" sheets:", wb.sheetnames)
    for ws in wb.worksheets:
        print(f" - [{ws.title}] dims={ws.calculate_dimension(force=False) if hasattr(ws,'calculate_dimension') else ''} state={ws.sheet_state}")
        for i, r in enumerate(ws.iter_rows(values_only=True)):
            if i >= maxrows: break
            print("    ", i, [ (str(v)[:30] if v is not None else None) for v in r[:maxcols]])
    wb.close()

p = ROOT + r"\Volve\Volve_Production_data\Production_data\Volve production data.xlsx"
print("== Volve production"); show(p, 5)
print(open(ROOT + r"\Volve\Volve_Production_data\Production_data\license.txt", encoding='utf-8', errors='replace').read()[:1400])

print("\n== RigData companions")
rig = ROOT + r"\RigData"
days = sorted(os.listdir(rig))
for d in days:
    data = os.path.join(rig, d, 'Data')
    names = sorted(os.listdir(data))
    print(d, [ (n[:58], round(os.path.getsize(os.path.join(data, n))/1e6, 1)) for n in names])

print("\n== RigData first workbook")
tds = sorted(glob.glob(glob.escape(rig) + r"\*\Data\*Time Data*.xlsx"))
print("candidates", len(tds))
t = time.time(); show(tds[0], 7, 60); print("open+peek sec", round(time.time()-t, 1))
