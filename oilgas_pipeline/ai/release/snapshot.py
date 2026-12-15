"""Register immutable local evidence. No implied approval or write to Bronze."""

import argparse
import hashlib
import json
import sqlite3
from pathlib import Path

import duckdb
import pyarrow.parquet as pq

ROOT = Path(__file__).resolve().parents[2]
OUTPUT = ROOT.parent / "oilgas_output"


def canonical(item):
    return json.dumps(
        item, sort_keys=True, separators=(",", ":"), allow_nan=False, default=str
    ).encode()


def digest(item):
    return hashlib.sha256(canonical(item)).hexdigest()


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def fingerprints(con, table, partitions=32):
    """SHA-256 of sorted row hashes per prefix, including multiplicity and typed schema."""
    import re

    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*\.[A-Za-z_][A-Za-z0-9_]*", table):
        raise ValueError("table")
    schema = [row[:2] for row in con.execute(f"describe {table}").fetchall()]
    # 64-character fixed length row hashes are concatenated in sorted order.
    rows = con.execute(
        f"""
      with hashes as (select sha256(to_json(t)) h from {table} t)
      select cast('0x'||left(h,4) as integer) % ? bucket, count(*),
             sha256(string_agg(h,'' order by h)) from hashes group by 1 order by 1
    """,
        [partitions],
    ).fetchall()
    return dict(
        schema=schema,
        partitions=partitions,
        rows=rows,
        algorithm=f"duckdb-{duckdb.__version__}/json-sha256-prefix16-mod-v1",
    )


def register(database, skip_long=False, marts=()):
    with sqlite3.connect(
        f"file:{OUTPUT.as_posix()}/state/manifest.sqlite?mode=ro", uri=True
    ) as state:
        tasks = state.execute(
            "select task_id,parser,parser_version,fingerprint,status from task order by 1"
        ).fetchall()
        if not tasks or any(t[-1] != "complete" for t in tasks):
            raise ValueError("incomplete run")
        sources = state.execute(
            "select rel_path,sha256,size_bytes from source_file order by 1"
        ).fetchall()
        files = state.execute(
            "select table_fq,file_rel_path,n_rows,sha256 from output_file order by 1,2"
        ).fetchall()
    inventory = {}
    present = {p.resolve() for p in (OUTPUT / "parquet").rglob("*.parquet")}
    for table, rel, rows, expected in files:
        path = (OUTPUT / rel.replace("\\", "/")).resolve()
        if path not in present or sha(path) != expected:
            raise ValueError(f"unregistered or changed file for {table}")
        present.remove(path)
        pf = pq.ParquetFile(path)
        if rows != pf.metadata.num_rows:
            raise ValueError(table)
        item = inventory.setdefault(
            table, {"rows": 0, "files": {}, "schema": digest(str(pf.schema_arrow))}
        )
        if item["schema"] != digest(str(pf.schema_arrow)):
            raise ValueError(f"schema drift {table}")
        item["files"][path.name] = expected
        item["rows"] += rows
    if present:
        raise ValueError("unregistered Parquet files")
    with duckdb.connect(
        str(database), read_only=True, config={"threads": 2, "memory_limit": "2GB"}
    ) as con:
        docs = {}
        for doc, rel, expected in con.sql(
            "select doc_id, stage_path, sha256 from mart.dim_document"
        ).fetchall():
            path = (OUTPUT / "documents" / rel).resolve()
            if (
                not path.is_relative_to((OUTPUT / "documents").resolve())
                or sha(path) != expected
                or doc in docs
            ):
                raise ValueError("document catalog mismatch")
            docs[doc] = dict(
                sha256=expected, source=rel, address=f"{expected}/{doc}{path.suffix}"
            )
        curated = {name: fingerprints(con, "mart." + name) for name in marts}
    excluded = [
        t for t in inventory if skip_long and t.startswith("VOLVE.WITSML_CURVE_VALUE_")
    ]
    record = dict(
        bronze="OILGAS_BRONZE",
        stage="@OILGAS_BRONZE.DOCUMENTS.SOURCE_DOCUMENTS",
        files=inventory,
        excluded=sorted(excluded),
        documents=docs,
        source_manifest=digest(sources),
        parsers=digest(tasks),
        loader=sha(ROOT / "load_snowflake.py"),
        curated=curated,
        coverage="Local Parquet and original bytes. Raw sources by manifest only. No Snowflake freeze.",
    )
    dest = OUTPUT / "snapshots" / (digest(record) + ".json")
    dest.parent.mkdir(exist_ok=True)
    if dest.exists():
        if dest.read_bytes() != canonical(record):
            raise ValueError("existing snapshot corrupted")
    else:
        with dest.open("xb") as stream:
            stream.write(canonical(record))
    return dest


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--database", type=Path, default=OUTPUT / "state/oilgas_local.duckdb"
    )
    parser.add_argument("--skip-long", action="store_true")
    parser.add_argument("--mart", action="append", default=[])
    args = parser.parse_args()
    print(register(args.database, args.skip_long, args.mart).stem)
