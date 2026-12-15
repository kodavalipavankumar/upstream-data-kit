"""Find LAS data lines with quote characters; explains the one LAS task that failed (a quoted note spanning two lines).
"""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from paths import OUTPUT, PARQUET, RESULTS, SRC, TMP  # noqa: E402,F401

import os, sqlite3, shlex
OUT = str(OUTPUT / "state" / "manifest.sqlite")
ROOT = SRC
db = sqlite3.connect(f"file:{OUT}?mode=ro", uri=True)
for tid, err in db.execute("select task_id, error from task where status='failed'"):
    print("FAILED", tid); print("  ", (err or '').strip().splitlines()[-1][:200])
for rel in [r[0] for r in db.execute("select rel_path from source_file where parser='las'")]:
    p = os.path.join(ROOT, rel.replace('/', '\\'))
    with open(p, encoding='latin-1') as f:
        in_a = False; quoted = bad = n = 0; ex = []; head = []
        for line in f:
            s = line.strip()
            if s.startswith('~'):
                in_a = s[1:].lower().startswith(('a', 'log_data', 'core_data')) or '_data' in s.lower(); head.append(s[:50]); continue
            if in_a and s and not s.startswith('#'):
                n += 1
                if '"' in s or "'" in s:
                    quoted += 1
                    try: shlex.split(s) if '"' in s else None
                    except ValueError:
                        bad += 1
                        if len(ex) < 3: ex.append((n, s[:230]))
    if quoted: print(os.path.basename(rel)[:70], 'rows', n, 'with quote chars', quoted, 'shlex failures', bad, 'sections', head[:9]); [print('   ', e) for e in ex]
