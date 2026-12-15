"""Profile HFTS-2: byte-identical files, LAS header variants, HDF5 datasets and attributes, and CSV heads.

Found: three byte-identical workbooks, LAS 1.2/2.0/3.0 with different null markers, and DAS files of 6,100 loci by 30 time steps.
"""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from paths import OUTPUT, PARQUET, RESULTS, SRC, TMP  # noqa: E402,F401

import os, collections, hashlib, random
import h5py, numpy as np
ROOT = SRC
H = ROOT + r"\HFTS2_FieldData"
def sha(p):
    h = hashlib.sha256()
    with open(p, 'rb') as f:
        for b in iter(lambda: f.read(1 << 20), b''): h.update(b)
    return h.hexdigest()
allf = []
for dp, dn, fn in os.walk(H):
    for f in fn: allf.append(os.path.join(dp, f))
print("files", len(allf))
print("non-h5 files:")
for p in sorted(allf):
    if not p.endswith('.h5'): print("  ", os.path.relpath(p, H)[len('inputs\\field_data\\'):][:105], os.path.getsize(p))
by = collections.defaultdict(list)
for p in allf:
    if not p.endswith('.h5'): by[sha(p)].append(os.path.relpath(p, H)[len('inputs\\field_data\\'):])
print("\nbyte-identical groups (non-h5):")
for k, v in by.items():
    if len(v) > 1: print("  ", v)

las = sorted(p for p in allf if p.lower().endswith('.las'))
print("\nLAS census")
vers = collections.Counter(); wraps = collections.Counter(); nulls = collections.Counter(); first = collections.Counter(); ncurves = []
for p in las:
    sec = None; v = {}; curves = []
    with open(p, 'rb') as f:
        for raw in f:
            s = raw.decode('latin-1').strip()
            if s.startswith('~'):
                sec = s[1].upper()
                if sec == 'A': break
                continue
            if not s or s.startswith('#'): continue
            if sec == 'V' or sec == 'W':
                k = s.split('.', 1)[0].strip().upper()
                v[k] = s
            if sec == 'C': curves.append(s)
    vers[v.get('VERS', '?')[:40]] += 1; wraps[v.get('WRAP', '?')[:40]] += 1; nulls[v.get('NULL', '?')[:50]] += 1
    first[(curves[0].split('.')[0].strip() + ' .' + curves[0].split('.', 1)[1].split()[0]) if curves else '?'] += 1; ncurves.append(len(curves))
print(vers.most_common()); print(wraps.most_common()); print(nulls.most_common()); print(first.most_common()); print("curves min/med/max", min(ncurves), sorted(ncurves)[len(ncurves)//2], max(ncurves))
p = las[0]
print("\nLAS head", os.path.basename(p))
with open(p, 'rb') as f: print(f.read(2600).decode('latin-1'))

print("\nHDF5")
h5s = sorted(p for p in allf if p.endswith('.h5'))
print("n", len(h5s), "dirs", collections.Counter(os.path.dirname(os.path.relpath(p, H))[len('inputs\\field_data\\'):] for p in h5s))
def dump(p):
    print("\n--", os.path.relpath(p, H)[len('inputs\\field_data\\fiber\\'):], os.path.getsize(p))
    with h5py.File(p, 'r') as f:
        print(" root attrs", {k: str(f.attrs[k])[:90] for k in list(f.attrs)[:30]})
        def v(n, o):
            if isinstance(o, h5py.Dataset):
                print(f"  DS {n} shape={o.shape} type={o.dtype} chunks={o.chunks} comp={o.compression} attrs={ {k: str(o.attrs[k])[:70] for k in list(o.attrs)[:12]} }")
                if o.ndim == 1 and o.shape[0] > 0: print("     first/last", o[0], o[o.shape[0]-1], "n", o.shape[0])
                elif o.ndim == 2 and o.shape[0] > 0 and o.shape[1] > 0: print("     [0,:4]", o[0, :min(4, o.shape[1])], " nan frac (first 200 rows)", float(np.isnan(o[:min(200, o.shape[0])]).mean()) if o.dtype.kind == 'f' else None)
            else:
                print(f"  GR {n} attrs={ {k: str(o.attrs[k])[:70] for k in list(o.attrs)[:14]} }")
        f.visititems(v)
random.seed(1)
for p in [h5s[0], h5s[-1]] + random.sample(h5s, 1): dump(p)
shapes = collections.Counter()
for p in h5s:
    with h5py.File(p, 'r') as f:
        sig = []
        f.visititems(lambda n, o: sig.append((n, o.shape, str(o.dtype))) if isinstance(o, h5py.Dataset) else None)
        shapes[(os.path.relpath(p, H).split(os.sep)[3], os.path.relpath(p, H).split(os.sep)[5] if len(os.path.relpath(p, H).split(os.sep)) > 6 else '', tuple((n, tuple(s[1:] if len(s) == 2 else ()), t) for n, s, t in sig))] += 1
print("\nsignatures"); [print(" ", v, k) for k, v in shapes.most_common(14)]
print("\nCSV heads")
for p in [p for p in allf if p.lower().endswith(('.csv', '.csvh'))][:7]:
    print(" ", os.path.basename(p), os.path.getsize(p));
    with open(p, 'rb') as f: print("   ", f.read(700).decode('latin-1').replace('\r', '').split('\n')[:3])
