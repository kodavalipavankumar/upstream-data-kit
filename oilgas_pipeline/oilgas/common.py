"""Shared helpers: configuration, Windows long paths, value parsing and atomic Parquet output."""
from __future__ import annotations

import datetime as dt
import hashlib
import os
import re
import tomllib
from collections import Counter, defaultdict
from pathlib import Path

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from .schemas import LOAD_COL, TABLES

PIPELINE_DIR = Path(__file__).resolve().parents[1]
NULL_MARKERS = {"", "-999.25", "-999.99", "-999.250", "NULL", "null", "NaN", "nan"}
ISSUE_TABLE = "CONTROL.DATA_QUALITY_ISSUE"
ISSUE_CAP_PER_FILE = 25
MAX_FILE_BYTES = 200 * 1024 * 1024  # Snowflake recommends staged Parquet files of about 100-250 MB
BUFFER_ROWS = 50_000


def load_config(path=None) -> dict:
    path = Path(path) if path else PIPELINE_DIR / "config.toml"
    with open(path, "rb") as f:
        cfg = tomllib.load(f)
    base = path.resolve().parent
    cfg["source_root"] = str((base / cfg["paths"]["source_root"]).resolve())
    cfg["output_root"] = str((base / cfg["paths"]["output_root"]).resolve())
    return cfg


def long_path(p: str) -> str:
    """Return an extended-length path; several Volve paths exceed 260 characters."""
    p = os.path.abspath(p)
    return p if os.name != "nt" or p.startswith("\\\\?\\") else "\\\\?\\" + p


def short_hash(text: str, n: int = 16) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:n]


def file_sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(long_path(path), "rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def to_float(s, nulls=NULL_MARKERS):
    """Parse a numeric text or cell. Returns None for null markers; raises ValueError on non-numeric text."""
    if s is None:
        return None
    if isinstance(s, bool):
        return float(s)
    if isinstance(s, (int, float)):
        v = float(s)
        return None if v != v or str(s) in nulls or v in (-999.25, -999.99) else v
    t = str(s).strip()
    return None if t in nulls else float(t)


def clean(s):
    if s is None:
        return None
    t = s.strip() if isinstance(s, str) else str(s)
    return t or None


def parse_iso_utc(s):
    """Parse ISO-8601 text. Returns naive UTC, or None when empty or lacking a UTC offset."""
    t = clean(s)
    if not t:
        return None
    d = dt.datetime.fromisoformat(t.replace("Z", "+00:00"))
    return None if d.tzinfo is None else d.astimezone(dt.timezone.utc).replace(tzinfo=None)


def norm_wellbore(name):
    """'NO 15/9-F-1 - Main Wellbore' -> '15/9-F-1'; '15/9-F-15A' -> '15/9-F-15 A'. This is the only Volve join key."""
    if not name:
        return None
    s = re.sub(r"\s+", " ", name.strip())
    s = re.sub(r"^NO\s+", "", s, flags=re.I).split(" - ")[0].strip().upper()
    return re.sub(r"^(15/9-(?:F-)?\d+)\s*([A-Z]+\d*)$", r"\1 \2", s)


def name_key(arr: pa.Array) -> pa.Array:
    """Grouping key for free-text company names: upper case, A-Z and 0-9 only, NULL when nothing is left."""
    k = pc.replace_substring_regex(pc.utf8_upper(arr), "[^A-Z0-9]", "")
    return pc.if_else(pc.equal(k, ""), pa.scalar(None, pa.string()), k)


class Sink:
    """Writes one task's output to temporary Parquet files, promoted atomically by commit()."""

    def __init__(self, output_root: str, task_id: str):
        self.root, self.task_id = output_root, task_id
        self.buffers = defaultdict(list)
        self.writers: dict[str, tuple] = {}
        self.parts = Counter()
        self.rows = Counter()
        self.finished = []  # (table, tmp_path, rows)

    def _dir(self, table: str) -> str:
        schema, name = table.split(".")
        d = long_path(os.path.join(self.root, "parquet", schema, name))
        os.makedirs(d, exist_ok=True)
        return d

    def _open(self, table: str):
        self.parts[table] += 1
        path = os.path.join(self._dir(table), f"{self.task_id}-{self.parts[table]:03d}.parquet.tmp")
        writer = pq.ParquetWriter(path, TABLES[table].arrow, compression="zstd", compression_level=3, use_dictionary=True, version="2.6")
        self.writers[table] = (writer, path, 0)

    def _close(self, table: str):
        writer, path, rows = self.writers.pop(table)
        writer.close()
        self.finished.append((table, path, rows))

    def _conform(self, table: str, data: pa.Table) -> pa.Table:
        schema = TABLES[table].arrow
        n = data.num_rows
        cols = []
        for field in schema:
            if field.name == LOAD_COL[0]:
                cols.append(pa.repeat(pa.scalar(self.task_id, pa.string()), n))
                continue
            col = data.column(field.name) if field.name in data.column_names else pa.nulls(n, field.type)
            if not col.type.equals(field.type):
                col = col.cast(field.type)
            if pa.types.is_string(field.type):  # Snowflake rejects empty Parquet values with MATCH_BY_COLUMN_NAME
                col = pc.if_else(pc.equal(col, ""), pa.scalar(None, pa.string()), col)
            cols.append(col)
        return pa.table(cols, schema=schema)

    def _write(self, table: str, data: pa.Table):
        if data.num_rows == 0:
            return
        if table not in self.writers:
            self._open(table)
        writer, path, rows = self.writers[table]
        writer.write_table(data, row_group_size=1_000_000)
        self.rows[table] += data.num_rows
        self.writers[table] = (writer, path, rows + data.num_rows)
        if os.path.getsize(path) >= MAX_FILE_BYTES:
            self._close(table)

    def add(self, table: str, rows: list[dict]):
        buf = self.buffers[table]
        buf.extend(rows)
        if len(buf) >= BUFFER_ROWS:
            self._flush(table)

    def _flush(self, table: str):
        buf = self.buffers[table]
        if buf:
            schema = TABLES[table].arrow
            self._write(table, self._conform(table, pa.Table.from_pylist(buf, schema=schema)))
            self.buffers[table] = []

    def add_arrow(self, table: str, data: pa.Table):
        self._write(table, self._conform(table, data))

    def _close_all(self):
        for table in list(self.buffers):
            self._flush(table)
        for table in list(self.writers):
            self._close(table)

    def commit(self, prior_outputs: list[str]) -> list[dict]:
        """Remove this task's previous outputs, then promote the new ones."""
        self._close_all()
        for rel in prior_outputs:
            old = long_path(os.path.join(self.root, rel))
            if os.path.exists(old):
                os.remove(old)
        outputs = []
        for table, tmp, rows in self.finished:
            final = tmp[: -len(".tmp")]
            os.replace(tmp, final)
            outputs.append({"table_fq": table, "file_rel_path": os.path.relpath(final, long_path(self.root)), "n_rows": rows, "size_bytes": os.path.getsize(final), "sha256": file_sha256(final)})
        return outputs

    def abort(self):
        for table in list(self.writers):
            try:
                self._close(table)
            except Exception:
                pass
        for _table, tmp, _rows in self.finished:
            if os.path.exists(tmp):
                os.remove(tmp)


class Ctx:
    """Everything a parser needs: source paths, the sink and bounded issue logging."""

    def __init__(self, cfg: dict, sink: Sink):
        self.cfg, self.sink = cfg, sink
        self.counts = Counter()

    def src(self, rel: str) -> str:
        return long_path(os.path.join(self.cfg["source_root"], rel))

    def issue(self, code, rel, location="", message="", excerpt=None, severity="warning"):
        key = (code, rel, severity)
        self.counts[key] += 1
        if self.counts[key] <= ISSUE_CAP_PER_FILE:
            self.sink.add(ISSUE_TABLE, [{"severity": severity, "code": code, "source_rel_path": rel, "location": str(location)[:300], "message": str(message)[:2000], "raw_excerpt": None if excerpt is None else str(excerpt)[:2000], "occurrence_count": 1}])

    def finish(self):
        for (code, rel, severity), n in self.counts.items():
            if n > ISSUE_CAP_PER_FILE:
                self.sink.add(ISSUE_TABLE, [{"severity": severity, "code": code, "source_rel_path": rel, "location": "summary", "message": f"{n - ISSUE_CAP_PER_FILE} further occurrences not logged individually.", "raw_excerpt": None, "occurrence_count": n - ISSUE_CAP_PER_FILE}])
