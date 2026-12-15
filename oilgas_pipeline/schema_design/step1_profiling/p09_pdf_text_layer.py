"""Sample PDFs from every source to see whether they have a text layer or need OCR.

Found: every sampled group has extractable text.
"""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from paths import OUTPUT, PARQUET, RESULTS, SRC, TMP  # noqa: E402,F401

import os, collections, random, time
import pypdfium2 as pdfium
ROOT = SRC
def probe(p, maxp=6):
    try:
        d = pdfium.PdfDocument(p)
    except Exception as e:
        return ('ERR', str(e)[:60], 0, 0)
    n = len(d); idx = sorted(set([0, n//2, n-1] + list(range(0, min(maxp, n))))) ; chars = 0; empty = 0
    for i in idx:
        pg = d[i]; tp = pg.get_textpage(); s = tp.get_text_range() or ''; tp.close(); pg.close()
        c = len(s.strip()); chars += c; empty += (c < 40)
    d.close()
    return ('OK', '', n, chars / max(len(idx), 1), empty / max(len(idx), 1))
groups = collections.defaultdict(list)
for dp, dn, fn in os.walk(ROOT):
    for f in fn:
        if f.lower().endswith('.pdf'):
            rel = os.path.relpath(dp, ROOT).split(os.sep)
            key = rel[0] if rel[0] != '.' else '(root)'
            if key == 'Volve': key = '/'.join(rel[1:4])[:60]
            groups[key].append(os.path.join(dp, f))
random.seed(5)
for k, ps in sorted(groups.items()):
    t = time.time(); res = [probe(p) for p in random.sample(ps, min(len(ps), 40))];
    ok = [r for r in res if r[0] == 'OK']
    print(f"{k:60s} n={len(ps):5d} sampled={len(res)} err={len(res)-len(ok)} pages_med={sorted(r[2] for r in ok)[len(ok)//2] if ok else 0} chars/page_med={sorted(int(r[3]) for r in ok)[len(ok)//2] if ok else 0} frac_empty_pages_mean={sum(r[4] for r in ok)/max(len(ok),1):.2f} sec={time.time()-t:.1f}")
print("\nNon-DDR PDF names (Volve other/Well tech):")
T = ROOT + r"\Volve\Volve_Well_technical_data\Well_technical_data"
for dp, dn, fn in os.walk(ROOT + r"\Volve"):
    if 'Daily Drilling report' in dp: continue
    for f in fn:
        if f.lower().endswith('.pdf'): print("  ", os.path.relpath(os.path.join(dp, f), ROOT)[:130], round(os.path.getsize(os.path.join(dp, f))/1e6, 2))
