"""Read the header of all 7,150 WITSML log files and list every (index type, mnemonic, unit, class, description).

This census is where the canonical drilling channels and their source mnemonics came from. Slow: about 7 minutes.
"""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from paths import OUTPUT, PARQUET, RESULTS, SRC, TMP  # noqa: E402,F401

import os, collections, json, re, time
from lxml import etree
ROOT = SRC
W = ROOT + r"\Volve\Volve_WITSML_Drilling\WITSML Realtime drilling data"
F = ROOT + r"\HFTS2_FieldData\inputs\field_data"
NS = '{http://www.witsml.org/schemas/1series}'
t0 = time.time()
cur = collections.Counter(); desc = {}; lognames = collections.Counter(); nfiles = 0; idx_unit = collections.Counter(); logs = {}; offsets = collections.Counter(); first_vals = 0
for dp, dn, fn in os.walk(W):
    parts = os.path.relpath(dp, W).split(os.sep)
    if len(parts) < 3 or parts[2] != 'log': continue
    for f in fn:
        if not f.endswith('.xml'): continue
        nfiles += 1
        p = os.path.join(dp, f)
        # only the header: stop at logData
        name = None; it = None; ctx = etree.iterparse(p, events=('end',), huge_tree=True)
        lg = None
        try:
            for ev, el in ctx:
                tag = el.tag.replace(NS, '')
                par = el.getparent()
                if par is not None and par.tag == NS + 'log':
                    if tag == 'name': name = el.text
                    elif tag == 'indexType': it = el.text
                if tag == 'logCurveInfo':
                    k = (el.findtext(NS + 'mnemonic'), el.findtext(NS + 'unit'), el.findtext(NS + 'classWitsml'), el.findtext(NS + 'curveDescription'))
                    cur[(it, ) + k] += 1
                if tag == 'mnemonicList': break
        finally:
            del ctx
        lognames[(it, name)] += 1
print("files", nfiles, "sec", round(time.time() - t0))
print("distinct (indexType, mnemonic, unit, class, desc):", len(cur))
out = str(RESULTS / "curve_census.json")
json.dump([list(k) + [v] for k, v in cur.most_common()], open(out, 'w', encoding='utf-8'), ensure_ascii=False)
print("log name census (top 40):")
for k, v in lognames.most_common(40): print("  ", v, k)
# Candidate drilling channels by description / class
pat = re.compile(r'hook|weight on bit|\bwob\b|torque|rotary|rpm|stand ?pipe|pump press|flow|rate of pen|\brop\b|bit depth|hole depth|block pos|mud (weight|density)|total gas|pit vol', re.I)
agg = collections.defaultdict(lambda: [0, collections.Counter(), collections.Counter()])
for (it, m, u, c, d), v in cur.items():
    if m and (pat.search(d or '') or pat.search(c or '') or pat.search(m or '')):
        a = agg[m]; a[0] += v; a[1][u] += v; a[2][(d or '')[:60]] += v
print("\ncandidate channels (top 90):")
for m, a in sorted(agg.items(), key=lambda x: -x[1][0])[:90]:
    print(f"  {m:22s} files={a[0]:5d} units={dict(a[1].most_common(4))} desc={a[2].most_common(1)[0][0]}")
print("\nFibres.xml depth-ish tags:")
txt = open(F + r"\fiber\Anadarko_B2H_(B4H)_CWC\Well\Fibres.xml", encoding='utf-8').read()
tags = collections.Counter(re.findall(r'<([A-Za-z0-9:_]+)[ >]', txt)); print([ (t, c) for t, c in tags.most_common() if re.search(r'depth|channel|loci|locus|offset|calib|md|tvd', t, re.I)])
for m in list(re.finditer(r'<[^>]*(depth|Depth)[^>]*>[^<]{0,60}', txt))[:12]: print("  ", m.group(0)[:100])
