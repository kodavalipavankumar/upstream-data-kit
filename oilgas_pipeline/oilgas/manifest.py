"""SQLite run state: source fingerprints, task status, output files. Only the parent process writes it."""
from __future__ import annotations

import json
import os
import sqlite3
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS source_file(rel_path TEXT PRIMARY KEY, size_bytes INT, mtime_ns INT, sha256 TEXT, classification TEXT, parser TEXT, reason TEXT, duplicate_of TEXT, task_id TEXT);
CREATE TABLE IF NOT EXISTS task(task_id TEXT PRIMARY KEY, parser TEXT, parser_version TEXT, fingerprint TEXT, status TEXT, started_at REAL, finished_at REAL, n_source_files INT, rows_json TEXT, failed_files_json TEXT, error TEXT);
CREATE TABLE IF NOT EXISTS output_file(file_rel_path TEXT PRIMARY KEY, table_fq TEXT, task_id TEXT, n_rows INT, size_bytes INT, sha256 TEXT);
CREATE TABLE IF NOT EXISTS run(run_id INTEGER PRIMARY KEY AUTOINCREMENT, started_at REAL, finished_at REAL, scope TEXT, workers INT, memory_budget_mb INT, tasks_run INT, tasks_failed INT, peak_rss_mb REAL, min_free_mb REAL);
"""


class Manifest:
    def __init__(self, output_root: str):
        os.makedirs(os.path.join(output_root, "state"), exist_ok=True)
        self.db = sqlite3.connect(os.path.join(output_root, "state", "manifest.sqlite"), timeout=60)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)

    def known_files(self) -> dict:
        return {r["rel_path"]: dict(r) for r in self.db.execute("SELECT rel_path,size_bytes,mtime_ns,sha256 FROM source_file")}

    def save_files(self, files: list[dict]):
        with self.db:
            self.db.execute("DELETE FROM source_file")
            self.db.executemany("INSERT INTO source_file VALUES(:rel_path,:size_bytes,:mtime_ns,:sha256,:classification,:parser,:reason,:duplicate_of,:task_id)", files)

    def task(self, task_id: str):
        r = self.db.execute("SELECT * FROM task WHERE task_id=?", (task_id,)).fetchone()
        return dict(r) if r else None

    def outputs_of(self, task_id: str) -> list[str]:
        return [r[0] for r in self.db.execute("SELECT file_rel_path FROM output_file WHERE task_id=?", (task_id,))]

    def record_task(self, t: dict, status: str, started: float, outputs: list[dict], failed_files: list[str], error: str | None, version: str):
        rows: dict[str, int] = {}
        for o in outputs:
            rows[o["table_fq"]] = rows.get(o["table_fq"], 0) + o["n_rows"]
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO task VALUES(?,?,?,?,?,?,?,?,?,?,?)", (t["task_id"], t["parser"], version, t["fingerprint"], status, started, time.time(), len(t["files"]), json.dumps(rows), json.dumps(failed_files), error))
            if status == "complete":
                self.db.execute("DELETE FROM output_file WHERE task_id=?", (t["task_id"],))
                self.db.executemany("INSERT OR REPLACE INTO output_file VALUES(:file_rel_path,:table_fq,:task_id,:n_rows,:size_bytes,:sha256)", [{**o, "task_id": t["task_id"]} for o in outputs])

    def start_run(self, scope: str, workers: int, budget: int) -> int:
        with self.db:
            return self.db.execute("INSERT INTO run(started_at,scope,workers,memory_budget_mb) VALUES(?,?,?,?)", (time.time(), scope, workers, budget)).lastrowid

    def finish_run(self, run_id: int, ran: int, failed: int, peak: float, min_free: float):
        with self.db:
            self.db.execute("UPDATE run SET finished_at=?,tasks_run=?,tasks_failed=?,peak_rss_mb=?,min_free_mb=? WHERE run_id=?", (time.time(), ran, failed, peak, min_free, run_id))
