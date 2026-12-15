"""Count every file by source and type, then read the first lines of every FracFocus and NLOG CSV.

Questions: how much data is there, what encodings, delimiters, quoting and header rows do the CSVs use?
Found: 26,171 files; FracFocus is quoted comma-separated UTF-8; NLOG uses ';' with decimal commas; Volve paths longer than 260 characters.
"""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from paths import OUTPUT, PARQUET, RESULTS, SRC, TMP  # noqa: E402,F401

import os, sys, collections, codecs
ROOT = SRC

# ---- filesystem summary
tot = collections.Counter(); size = collections.Counter(); files = 0; bytes_ = 0
for dp, dn, fn in os.walk(ROOT):
    rel = os.path.relpath(dp, ROOT).split(os.sep)
    top = rel[0] if rel[0] != '.' else '(root)'
    if top == 'Volve' and len(rel) > 1: top = 'Volve/' + rel[1]
    for f in fn:
        ext = os.path.splitext(f)[1].lower() or '(none)'
        s = os.path.getsize(os.path.join(dp, f))
        tot[(top, ext)] += 1; size[(top, ext)] += s; files += 1; bytes_ += s
print("TOTAL files", files, "bytes", bytes_)
for k in sorted(tot): print(f"  {k[0]:34s} {k[1]:10s} n={tot[k]:6d} MB={size[k]/1e6:10.1f}")

def sniff(path):
    with open(path, 'rb') as f: raw = f.read(4_000_000)
    bom = None
    for name, b in (('utf-8-sig', codecs.BOM_UTF8), ('utf-16', codecs.BOM_UTF16_LE), ('utf-16', codecs.BOM_UTF16_BE)):
        if raw.startswith(b): bom = name; break
    enc = bom
    if not enc:
        try:
            raw[:len(raw)-4].decode('utf-8'); enc = 'utf-8'
        except UnicodeDecodeError as e:
            enc = 'not-utf8@%d(byte %02x)' % (e.start, raw[e.start])
    nl = 'CRLF' if b'\r\n' in raw[:200000] else 'LF'
    first = raw[:3000].split(b'\n')[0]
    d = collections.Counter({c: first.count(c.encode()) for c in ',;\t|'})
    return enc, nl, d.most_common(1)[0], raw

print("\n==== CSV layouts")
cands = []
for sub in ('FracFocusCSV', 'NLOG'):
    for f in sorted(os.listdir(os.path.join(ROOT, sub))):
        if f.lower().endswith(('.csv', '.txt')): cands.append(os.path.join(ROOT, sub, f))
for p in cands:
    rel = os.path.relpath(p, ROOT)
    enc, nl, delim, raw = sniff(p)
    head = raw[:1500].decode('latin-1').split('\n')[:3]
    print(f"\n{rel} size={os.path.getsize(p)} enc={enc} nl={nl} delim={delim}")
    for h in head: print('   |', h[:700].rstrip())
