"""Check that XML, HTML and PDF daily reports pair up by file name, and list every element path in 403 sampled XML reports.

Found: 1,759 reports in each format with the same stems; the element paths that became the DDR_* tables.
"""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from paths import OUTPUT, PARQUET, RESULTS, SRC, TMP  # noqa: E402,F401

import os, collections, random, re
from lxml import etree, html
ROOT = SRC
T = ROOT + r"\Volve\Volve_Well_technical_data\Well_technical_data"
X, H, P = T + r"\Daily Drilling Report - XML Version", T + r"\Daily Drilling Report - HTML Version", T + r"\Daily Drilling report - PDF Version"
xs = {os.path.splitext(f)[0] for f in os.listdir(X)}; hs = {os.path.splitext(f)[0] for f in os.listdir(H)}; ps = {os.path.splitext(f)[0] for f in os.listdir(P)}
print("counts xml/html/pdf", len(xs), len(hs), len(ps), "all3", len(xs & hs & ps), "xml-only", list(xs - hs)[:5], "pdf not in xml", list(ps - xs)[:5])
wellpat = collections.Counter(re.sub(r'_\d{4}_\d{2}_\d{2}$', '', x) for x in xs); print("wells in filename", len(wellpat), wellpat.most_common(40))

random.seed(3)
names = sorted(xs); sample = random.sample(names, 400) + names[:3]
paths = collections.Counter(); roots = collections.Counter(); ops = collections.Counter(); errs = 0; attrs = collections.Counter()
for n in sample:
    try: t = etree.parse(os.path.join(X, n + '.xml'))
    except Exception as e: errs += 1; print('ERR', n, e); continue
    r = t.getroot(); q = etree.QName(r); roots[(q.localname, q.namespace, r.get('version'))] += 1
    seen = set()
    for e in r.iter():
        if not isinstance(e.tag, str): continue
        path = '/'.join(etree.QName(a).localname for a in reversed(list(e.iterancestors()))) + '/' + etree.QName(e).localname
        if path not in seen: seen.add(path); paths[path] += 1
        for a in e.attrib: attrs[(etree.QName(e).localname, a)] += 1
print("roots", roots.most_common(), "errs", errs)
print("paths (file coverage of %d):" % len(sample))
for p, c in sorted(paths.items()): print(f"  {c:4d} {p}")
print("attrs", attrs.most_common(20))

# print one complete rich report, values truncated
n = '15_9_F_14_2008_06_13'
txt = open(os.path.join(X, n + '.xml'), encoding='utf-8', errors='replace').read()
print("\n=== sample xml head\n", txt[:3800])
ht = open(os.path.join(H, n + '.html'), encoding='utf-8', errors='replace').read()
d = html.fromstring(ht); print("\n=== html text head\n", re.sub(r'\s+', ' ', d.text_content())[:900])
