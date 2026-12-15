"""Build the two hand-off archives next to the source folder. Reads local files only; uploads nothing.

    python make_zips.py codebase   oilgas_codebase.zip: the code, dbt project, SQL and docs, rooted at upstream_data_kit/
    python make_zips.py samples    OilGasDemo_Samples.zip: one raw file per kind of source file, plus sample rows of
                                   every bronze table and every silver and gold model (run validate.py first)
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import os
import sqlite3
import sys
import zipfile
from collections import Counter

import duckdb

from oilgas.common import PIPELINE_DIR, load_config, long_path
from oilgas.schemas import TABLES
from ops.export import checked_index

KIT = PIPELINE_DIR.parent
FULL_FILE_MAX = 2 * 1024 * 1024  # a raw sample larger than this is cut to its first HEAD_BYTES
HEAD_BYTES = 64 * 1024
SAMPLES_CAP = 40 * 1024 * 1024
ROWS = 200


def codebase(out):
    # Archive reviewed Git blobs, never workspace files or an untracked checkout.
    sources = checked_index()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in sources.items():
            z.writestr(f"upstream_data_kit/{name}", data)
    print(f"{out}: {len(sources)} files, {os.path.getsize(out) / 1e6:.1f} MB")


def pick_raw(cfg):
    """One file per kind: top folder x classification x parser x extension. The smallest file stands for its kind."""
    db = sqlite3.connect(os.path.join(cfg["output_root"], "state", "manifest.sqlite"))
    kinds = {}
    for rel, size, cls, parser, reason in db.execute("SELECT rel_path, size_bytes, classification, parser, reason FROM source_file ORDER BY size_bytes, rel_path"):
        ext = os.path.splitext(rel)[1].lower() or "(none)"
        key = (rel.split("/")[0] if "/" in rel else "_root", cls, parser or "-", ext)
        kinds.setdefault(key, {"rel_path": rel, "size_bytes": size, "reason": reason or "", "files_of_kind": 0})["files_of_kind"] += 1
    return kinds


def csv_bytes(cursor):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([d[0] for d in cursor.description])
    w.writerows(cursor.fetchall())
    return buf.getvalue().encode("utf-8")


def samples(cfg, out):
    local = os.path.join(cfg["output_root"], "state", "oilgas_local.duckdb")
    if not os.path.exists(local):
        sys.exit("Run validate.py first: the silver and gold samples come from its local dbt build.")
    kinds, used, entries = pick_raw(cfg), 0, []
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for (top, cls, parser, ext), k in sorted(kinds.items()):
            src = os.path.join(cfg["source_root"], k["rel_path"])
            if "connection details" in k["reason"]:  # left out of the load for this reason, so not shared in samples either
                entries.append({"zip_path": None, "source_rel_path": k["rel_path"], "classification": cls, "parser": parser, "extension": ext,
                                "files_of_kind": k["files_of_kind"], "source_bytes": k["size_bytes"], "mode": "withheld: " + k["reason"]})
                continue
            full = k["size_bytes"] <= FULL_FILE_MAX and used + k["size_bytes"] <= SAMPLES_CAP * 0.6
            name = f"raw/{top}/{cls}__{parser}__{ext.lstrip('.') or 'none'}/{os.path.basename(k['rel_path'])}" + ("" if full else ".head")
            with open(long_path(src), "rb") as f:
                data = f.read() if full else f.read(HEAD_BYTES)
            z.writestr(name, data)
            used += len(data)
            entries.append({"zip_path": name, "source_rel_path": k["rel_path"], "classification": cls, "parser": parser, "extension": ext,
                            "files_of_kind": k["files_of_kind"], "source_bytes": k["size_bytes"], "mode": "full_file" if full else f"first_{HEAD_BYTES}_bytes"})
        picked = [e["source_rel_path"] for e in entries if e["zip_path"]]
        con = duckdb.connect()
        con.execute("CREATE TEMP TABLE picked(p VARCHAR)")
        con.executemany("INSERT INTO picked VALUES (?)", [[p] for p in picked])
        root = os.path.join(cfg["output_root"], "parquet").replace("\\", "/")
        tables = Counter()
        for t in TABLES.values():
            if not os.path.isdir(os.path.join(root, t.schema, t.name)):
                continue
            src = f"read_parquet('{root}/{t.schema}/{t.name}/*.parquet')"
            cols = [c[0] for c in t.columns]
            path = next((c for c in ("source_rel_path", "rel_path", "xml_rel_path") if c in cols), None)
            # Rows from the sampled raw files first, so a raw sample and its parsed rows can be read side by side.
            order = f"ORDER BY ({path} IN (SELECT p FROM picked)) DESC" if path else ""
            z.writestr(f"bronze/{t.schema}/{t.name}.csv", csv_bytes(con.execute(f"SELECT * FROM {src} {order} LIMIT {ROWS}")))
            tables["bronze"] += 1
        gold = duckdb.connect(local, read_only=True)
        for schema, name in gold.execute("SELECT table_schema, table_name FROM information_schema.tables ORDER BY 1, 2").fetchall():
            layer = "gold" if schema == "MART" else "silver"
            z.writestr(f"{layer}/{schema}/{name.upper()}.csv", csv_bytes(gold.execute(f'SELECT * FROM "{schema}"."{name}" LIMIT {ROWS}')))
            tables[layer] += 1
        z.writestr("manifest.json", json.dumps({"raw": entries, "tables": dict(tables)}, indent=1))
        z.writestr("README.md", README.format(kinds=len(entries), rows=ROWS, head=HEAD_BYTES // 1024, full=FULL_FILE_MAX // (1024 * 1024), **tables))
    print(f"{out}: {len(entries)} raw kinds, {dict(tables)} tables, {os.path.getsize(out) / 1e6:.1f} MB")


README = """# OilGasDemo samples

What the raw dumps look like, and what each layer makes of them. Built by `oilgas_pipeline/make_zips.py samples`.

- `raw/<top folder>/<classification>__<parser>__<extension>/`: one file for each of the {kinds} kinds of source file
  (top folder x classification x parser x extension), the smallest of its kind. Files up to {full} MB are whole; larger
  ones are cut to their first {head} KiB and end in `.head` (a cut file can end inside a record).
  `classification` says what the pipeline did with the kind: parsed into tables, kept as a document, or left out
  (duplicate, excluded, supporting, unsupported). A kind whose files hold server connection details is listed in
  `manifest.json` but not included.
- `bronze/<SCHEMA>/<TABLE>.csv`: up to {rows} rows of each of the {bronze} bronze tables (OILGAS_BRONZE), taken from the
  sampled raw files where the table has a source path column.
- `silver/<SCHEMA>/<MODEL>.csv`: up to {rows} rows of each of the {silver} silver models (OILGAS_SILVER, dbt views).
- `gold/MART/<MODEL>.csv`: up to {rows} rows of each of the {gold} gold models (OILGAS_GOLD_DEV / _PROD.MART, the star schema).
- `manifest.json`: every raw sample with its source path, kind, size and how many files share its kind.

Silver and gold rows are the first {rows} of each model, not the rows of the sampled raw files.
See the project operator guide for the data pipeline prerequisites.
"""


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("what", choices=["codebase", "samples"])
    ap.add_argument("--config")
    args = ap.parse_args()
    cfg = load_config(args.config)
    if args.what == "codebase":
        codebase(KIT / "oilgas_codebase.zip")
    else:
        samples(cfg, KIT / "OilGasDemo_Samples.zip")


if __name__ == "__main__":
    main()
