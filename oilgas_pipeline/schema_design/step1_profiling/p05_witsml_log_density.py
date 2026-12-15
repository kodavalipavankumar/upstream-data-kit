"""Fully parse 350 sampled WITSML log files to measure rows, curves, null density and unit variety.

Found: about 36 million rows and over a billion values in total, index types 'date time' and 'measured depth', and the same mnemonic in different units across service companies.
"""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from paths import OUTPUT, PARQUET, RESULTS, SRC, TMP  # noqa: E402,F401

import os, collections, random, time, statistics as st
from lxml import etree
ROOT = SRC
W = ROOT + r"\Volve\Volve_WITSML_Drilling\WITSML Realtime drilling data"
NS = '{http://www.witsml.org/schemas/1series}'
random.seed(11)

def show_meta(sub, n=700):
    p = os.path.join(W, sub); print("\n== ", sub); print(open(p, encoding='utf-8', errors='replace').read()[:n])
show_meta('MetaFileInfo.txt', 500)
show_meta(r"Norway-Statoil-NO 15_$47$_9-F-11\MetaFileInfo.txt", 400)
show_meta(r"Norway-Statoil-NO 15_$47$_9-F-11\1\log\MetaFileInfo.txt")
show_meta(r"Norway-Statoil-NO 15_$47$_9-F-11\1\log\1\MetaFileInfo.txt", 900)
show_meta(r"Norway-Statoil-NO 15_$47$_9-F-11\1\log\1\7\MetaFileInfo.txt")
show_meta(r"Norway-Statoil-NO 15_$47$_9-F-11\1\log\2\MetaFileInfo.txt", 900)

logs = []
for dp, dn, fn in os.walk(W):
    parts = os.path.relpath(dp, W).split(os.sep)
    if len(parts) >= 3 and parts[2] == 'log':
        for f in fn:
            if f.endswith('.xml'): logs.append((os.path.join(dp, f), parts))
print("\nlog xml files", len(logs))
sample = random.sample(logs, 350)
census = collections.Counter(); nrows = []; nmn = []; dens = []; rowbytes = []; mism = collections.Counter(); mn = collections.Counter(); units = collections.Counter(); perpath = collections.Counter(); svc = collections.Counter(); names = collections.Counter()
t0 = time.time(); total = 0
for p, parts in sample:
    size = os.path.getsize(p); total += size
    hdr = {}; lci = 0; rows = 0; non = 0; cells = 0; bad = 0; mlist = None; ulist = None; nulls = set()
    lci_mn = []
    for ev, el in etree.iterparse(p, events=('end',), huge_tree=True, tag=None):
        t = el.tag.replace(NS, '') if isinstance(el.tag, str) else ''
        if t in ('indexType', 'indexCurve', 'direction', 'nullValue', 'serviceCompany', 'name') and t not in hdr and el.getparent() is not None and el.getparent().tag == NS + 'log':
            hdr[t] = el.text
        if t == 'logCurveInfo':
            lci += 1; lci_mn.append(el.findtext(NS + 'mnemonic'))
            nv = el.findtext(NS + 'nullValue')
            if nv is not None: nulls.add(nv)
        elif t == 'mnemonicList': mlist = el.text.split(',')
        elif t == 'unitList': ulist = el.text.split(',')
        elif t == 'data':
            f = (el.text or '').split(',')
            rows += 1; cells += len(f)
            if mlist and len(f) != len(mlist): bad += 1
            non += sum(1 for x in f[1:] if x != '' and x not in ('-999.25',))
            el.clear()
            while el.getprevious() is not None: del el.getparent()[0]
    census[(parts[3] if len(parts) > 3 else '?', hdr.get('indexType'), hdr.get('direction'), hdr.get('nullValue'), hdr.get('indexCurve'))] += 1
    svc[hdr.get('serviceCompany')] += 1; names[hdr.get('name')] += 1
    nrows.append(rows); nmn.append(len(mlist or [])); rowbytes.append(size / max(rows, 1)); dens.append(non / max((cells - rows), 1))
    if mlist:
        if ulist is None or len(ulist) != len(mlist): mism['unit_len'] += 1
        if lci != len(mlist): mism['lci_vs_mnemonic'] += 1
        if set(lci_mn) - set(mlist): mism['lci_not_in_list'] += 1
        if set(mlist[1:]) - set(lci_mn): mism['list_not_in_lci'] += 1
    if bad: mism['rows_wrong_fields_files'] += 1
    for m, u in zip(mlist or [], ulist or []): mn[m] += 1; units[(m, u)] += 1
sec = time.time() - t0
print(f"sample bytes {total/1e6:.0f} MB in {sec:.0f}s = {total/1e6/sec:.0f} MB/s (DOM-clearing iterparse + split)")
print("census path/indexType/direction/null/indexCurve:")
for k, v in census.most_common(12): print("  ", k, v)
print("rows per file median/max", st.median(nrows), max(nrows), " mnemonics median/min/max", st.median(nmn), min(nmn), max(nmn))
print("bytes per row median", int(st.median(rowbytes)), "density of non-null median/mean", round(st.median(dens), 3), round(st.mean(dens), 3))
print("alignment mismatches", dict(mism))
print("service", svc.most_common(8)); print("names", names.most_common(14))
print("distinct mnemonics", len(mn)); print("top", mn.most_common(40))
tb = 19.31e9
est_rows = tb / st.mean(rowbytes); print(f"estimated total rows ~{est_rows/1e6:.0f}M ; est non-null values ~{est_rows*st.mean(nmn)*st.mean(dens)/1e9:.2f}B")
print("unit variety for sample mnemonics:")
by = collections.defaultdict(collections.Counter)
for (m, u), c in units.items(): by[m][u] += c
print({m: dict(by[m]) for m, _ in mn.most_common(12)})
