"""Census the WITSML tree by object type and print the structure of each object type; confirm the 08-27 workbook was already truncated in the publisher's ZIP.

Found: 10 object types, all WITSML 1.4.1.1 in one namespace; logs split into 10,000-row files; the truncated workbook has the same CRC as the publisher's archive entry.
"""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from paths import OUTPUT, PARQUET, RESULTS, SRC, TMP  # noqa: E402,F401

import os, collections, random, zipfile, zlib
from lxml import etree
ROOT = SRC
W = ROOT + r"\Volve\Volve_WITSML_Drilling\WITSML Realtime drilling data"
random.seed(7)

# --- 08-27 corrupt workbook: compare against outer ZIP
p27 = ROOT + r"\RigData\2023_08_27\Data\UT_WR 313 H002_Time Data_08272023.xlsx"
with zipfile.ZipFile(ROOT + r"\RigData.zip") as z:
    m = [i for i in z.infolist() if i.filename.endswith('H002_Time Data_08272023.xlsx')]
    print("outer zip entries:", [(i.filename, i.file_size, hex(i.CRC)) for i in m])
    for i in m:
        print(" outer testzip-like read ok; crc match:", zlib.crc32(z.read(i)) == i.CRC)
with open(p27, 'rb') as f: data = f.read()
print(" local size", len(data), "crc", hex(zlib.crc32(data)), "EOCD at", data.rfind(b'PK\x05\x06'), "central dirs", data.count(b'PK\x01\x02'), "local headers", data.count(b'PK\x03\x04'))
print(" tail", data[-60:])

# --- classify WITSML
objs = collections.Counter(); sizes = collections.defaultdict(list); wells = set(); meta = 0; paths = collections.defaultdict(list)
for dp, dn, fn in os.walk(W):
    rel = os.path.relpath(dp, W).split(os.sep)
    if rel[0] != '.': wells.add(rel[0])
    for f in fn:
        fp = os.path.join(dp, f)
        if not f.lower().endswith('.xml'): meta += 1; continue
        if len(rel) >= 2 and rel[1] == '_wellInfo': o = '_wellInfo'
        elif len(rel) >= 3: o = rel[2]
        else: o = '/'.join(rel)
        objs[o] += 1; s = os.path.getsize(fp); sizes[o].append(s); paths[o].append(fp)
print("wells dirs", len(wells), "non-xml", meta)
for o, n in objs.most_common(): print(f"  {o:20s} n={n:6d} totalMB={sum(sizes[o])/1e6:9.1f} max={max(sizes[o])/1e6:7.2f}MB")

# --- root/namespace census over samples of each type
print("\n== root/ns census")
census = collections.Counter(); errs = collections.Counter()
for o, ps in paths.items():
    for p in random.sample(ps, min(len(ps), 150)):
        try:
            for ev, el in etree.iterparse(p, events=('start',), recover=False, huge_tree=True):
                census[(o, etree.QName(el).localname, etree.QName(el).namespace, el.get('version'))] += 1
                break
        except Exception as e:
            errs[(o, type(e).__name__, str(e)[:80])] += 1
for k, v in sorted(census.items(), key=lambda x: str(x[0])): print("  ", k, v)
print("  errors", errs.most_common(10))

# --- structure of one file by type, values truncated
def outline(p, depth=3, maxchild=14):
    t = etree.parse(p, etree.XMLParser(huge_tree=True))
    def rec(e, d, ind):
        tag = etree.QName(e).localname
        attr = dict(list(e.attrib.items())[:6])
        tx = (e.text or '').strip()[:80]
        print('  ' * ind + tag, attr if attr else '', repr(tx) if tx else '')
        if d <= 0: return
        seen = collections.Counter()
        for c in e:
            if not isinstance(c.tag, str): continue
            n = etree.QName(c).localname
            seen[n] += 1
            if seen[n] <= 1 or (n == 'logCurveInfo' and seen[n] <= 3): rec(c, d - 1, ind + 1)
        if any(v > 1 for v in seen.values()): print('  ' * (ind + 1) + '[counts]', {k: v for k, v in seen.items() if v > 1})
    rec(t.getroot(), depth, 0)

for o in ('log',):
    ps = sorted(paths[o], key=lambda p: os.path.getsize(p))
    p = ps[len(ps) // 2]
    print("\n== outline", o, os.path.relpath(p, W)); outline(p, 4)
for o in ('trajectory', 'message', 'rig', '_wellInfo', '_wellboreInfo', 'bhaRun', 'tubular', 'wbGeometry', 'mudLog'):
    if not paths.get(o): continue
    p = paths[o][0]
    print("\n== outline", o, os.path.relpath(p, W)); outline(p, 3)
for n in ('MetaFileInfo.txt',):
    p = os.path.join(W, n); print("\n== ", n); print(open(p, encoding='utf-8', errors='replace').read()[:900])
for sub in (r"Norway-Statoil-NO 15_$47$_9-F-11\MetaFileInfo.txt", r"Norway-Statoil-NO 15_$47$_9-F-11\1\log\MetaFileInfo.txt", r"Norway-Statoil-NO 15_$47$_9-F-11\1\log\1\MetaFileInfo.txt", r"Norway-Statoil-NO 15_$47$_9-F-11\1\log\1\7\MetaFileInfo.txt"):
    p = os.path.join(W, sub); print("\n== ", sub); print(open(p, encoding='utf-8', errors='replace').read()[:900])
