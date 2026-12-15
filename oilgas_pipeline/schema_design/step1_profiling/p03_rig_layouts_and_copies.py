"""Compare the header layout of all 25 rig telemetry workbooks and check whether copies under Plots are identical to Data.

Found: four header layouts, a truncated 2023-08-27 workbook, Plots copies that differ byte for byte, and TXT exports for three days.
"""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from paths import OUTPUT, PARQUET, RESULTS, SRC, TMP  # noqa: E402,F401

import os, glob, hashlib, zipfile, collections
import openpyxl
ROOT = SRC
rig = ROOT + r"\RigData"
def sha(p):
    h = hashlib.sha256()
    with open(p, 'rb') as f:
        for b in iter(lambda: f.read(1 << 20), b''): h.update(b)
    return h.hexdigest()[:16]

tds = sorted(glob.glob(glob.escape(rig) + r"\*\Data\*Time Data*.xlsx"))
layouts = collections.defaultdict(list)
for p in tds:
    try:
        wb = openpyxl.load_workbook(p, read_only=True, data_only=True)
    except Exception as e:
        with open(p, 'rb') as f: head = f.read(600)
        print('UNREADABLE', os.path.basename(p), os.path.getsize(p), type(e).__name__, e, head[:600])
        continue
    ws = wb.worksheets[0]
    rows = []
    for i, r in enumerate(ws.iter_rows(values_only=True)):
        rows.append(r)
        if i >= 5: break
    firstdata = next((i for i, r in enumerate(rows) if i and r[0] is not None), None)
    hdr = tuple(rows[0])
    layouts[hdr].append(os.path.basename(p)[:40])
    print(os.path.basename(p)[10:50], wb.sheetnames, ws.calculate_dimension(), 'first_data_row', firstdata, 'first', rows[firstdata][:2] if firstdata else None, type(rows[firstdata][0]).__name__, type(rows[firstdata][1]).__name__)
    wb.close()
print("\nDistinct header layouts:", len(layouts))
for h, fs in layouts.items():
    print(len(fs), fs[:3], '\n   ', list(h))

print("\n== Copies under Plots vs Data")
same = diff = 0; missing = 0
for p in glob.glob(glob.escape(rig) + r"\*\Plots\Code_*\*.xlsx"):
    d = os.path.dirname(os.path.dirname(os.path.dirname(p)))
    q = os.path.join(d, 'Data', os.path.basename(p))
    if not os.path.exists(q):
        missing += 1; print(" no Data twin:", os.path.relpath(p, rig)[:110]); continue
    if sha(p) == sha(q): same += 1
    else: diff += 1; print(" DIFF:", os.path.relpath(p, rig)[:110], os.path.getsize(p), os.path.getsize(q))
print("identical", same, "different", diff, "no twin", missing)

print("\n== All other xlsx under RigData")
others = [p for p in glob.glob(glob.escape(rig) + r"\**\*.xls*", recursive=True) if 'Time Data' not in os.path.basename(p)]
for p in others: print(' ', os.path.relpath(p, rig)[:120], os.path.getsize(p))

print("\n== READMEs")
for p in glob.glob(glob.escape(rig) + r"\*\Plots\Code_*\README.txt")[:1]:
    print(open(p, encoding='utf-8', errors='replace').read()[:800])

print("\n== TXT companion")
txts = sorted(glob.glob(glob.escape(rig) + r"\*\Data\*.txt"))
print("txt in Data:", [(os.path.basename(p)[10:45], os.path.getsize(p)) for p in txts])
for p in txts[:1]:
    with open(p, 'rb') as f: raw = f.read(3000)
    print(raw[:1400])
print("sha of txts:", [sha(p) for p in txts])

print("\n== ZIP companions")
for p in sorted(glob.glob(glob.escape(rig) + r"\*\Data\*.zip"))[:8]:
    with zipfile.ZipFile(p) as z:
        print(os.path.basename(p)[10:45], [(i.filename[:60], i.file_size) for i in z.infolist()][:4])
