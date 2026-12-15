"""Loader control flow against a fake Snowflake connection.

This proves resume and duplicate-prevention logic only. It does not prove behavior on a real account.
"""
import argparse
import os
import tempfile
import time
import unittest
from unittest import mock

import load_snowflake as ls
from oilgas.manifest import Manifest

TABLE = "DOCUMENTS.SOURCE_ATTRIBUTION"


class FakeCursor:
    def __init__(self, world):
        self.w, self.description, self.result = world, [("status",)], []

    def execute(self, sql, params=None):
        self.w.log.append(sql)
        self.result, self.description = [], [("status",)]
        if sql.startswith("PUT") and self.w.put_failures:
            self.w.put_failures -= 1
            raise RuntimeError("minimum throughput was specified at 1 B/s, but throughput of 0 B/s was observed")
        if "CURRENT_WAREHOUSE()" in sql:
            self.result = [("WH",)]
        elif "SELECT TABLE_NAME,TASK_ID,FILE_NAME,SHA256" in sql:
            self.result = list(self.w.state)
        elif sql.startswith("COPY INTO"):
            names = sql.split("FILES = (")[1].split(")")[0].replace("'", "").split(",")
            self.description = [(c,) for c in ("file", "status", "rows_parsed", "rows_loaded")]
            self.result = [(f"{TABLE}/{n}", "LOADED", self.w.rows, self.w.rows) for n in names]
        elif sql.startswith("SELECT COUNT(*) FROM"):
            self.result = [(2,)]
        elif "LOAD_TASK_ID, COUNT(*)" in sql:
            self.description = [("a",), ("b",)]
            self.result = [("t1", 2)]
        return self

    def executemany(self, sql, seq):
        self.w.log.append(sql)
        if sql.startswith("INSERT INTO") and "LOAD_STATE" in sql:
            self.w.pending = [(r[0], r[1], r[2], r[3]) for r in seq]

    def fetchall(self):
        return self.result

    def fetchone(self):
        return self.result[0]


class FakeCon:
    def __init__(self):
        self.log, self.state, self.rows, self.pending, self.put_failures = [], [], 2, [], 0

    def cursor(self):
        return FakeCursor(self)


def setup(root, sha="aaa"):
    os.makedirs(os.path.join(root, "state"), exist_ok=True)
    m = Manifest(root)
    file_rel = os.path.join("parquet", "DOCUMENTS", "SOURCE_ATTRIBUTION", "t1-001.parquet")
    t = {"task_id": "t1", "parser": "attribution", "fingerprint": "f", "files": []}
    m.record_task(t, "complete", time.time(), [{"table_fq": TABLE, "file_rel_path": file_rel, "n_rows": 2, "size_bytes": 10, "sha256": sha}], [], None, "1")
    m.db.close()
    return {"output_root": root, "snowflake": {"database": "DB", "stage": "ST"}}, "t1-001.parquet"


def args():
    return argparse.Namespace(table=[TABLE], skip_long=False)


def statements_like(log, prefix):
    return [s for s in log if s.startswith(prefix)]


class Loader(unittest.TestCase):
    def run_load(self, cfg, con):
        with mock.patch.object(ls, "connect", return_value=con):
            return ls.load(args(), cfg)

    def test_first_load_then_resume_is_a_no_op(self):
        with tempfile.TemporaryDirectory() as root:
            cfg, name = setup(root)
            con = FakeCon()
            self.assertEqual(self.run_load(cfg, con), 0)
            self.assertEqual(len(statements_like(con.log, "PUT")), 1)
            self.assertEqual(len(statements_like(con.log, "COPY INTO")), 1)
            self.assertFalse(any("FORCE" in s for s in con.log), "COPY must never force a reload")
            self.assertIn("COMMIT", con.log)
            con2 = FakeCon()
            con2.state = [(TABLE, "t1", name, "aaa")]
            self.run_load(cfg, con2)
            self.assertEqual(statements_like(con2.log, "PUT") + statements_like(con2.log, "COPY INTO"), [])

    def test_changed_file_replaces_old_rows_in_one_transaction(self):
        with tempfile.TemporaryDirectory() as root:
            cfg, name = setup(root, sha="bbb")
            con = FakeCon()
            con.state = [(TABLE, "t1", name, "aaa")]
            self.run_load(cfg, con)
            order = [s.split()[0] for s in con.log if s.split()[0] in ("REMOVE", "PUT", "BEGIN", "DELETE", "COPY", "COMMIT")]
            self.assertEqual(order[:3], ["REMOVE", "PUT", "BEGIN"])
            self.assertLess(order.index("DELETE"), order.index("COPY"))
            self.assertLess(order.index("COPY"), order.index("COMMIT"))

    def test_stalled_upload_is_retried_one_file_at_a_time(self):
        with tempfile.TemporaryDirectory() as root:
            cfg, _name = setup(root)
            con = FakeCon()
            con.put_failures = 2
            with mock.patch.object(ls.time, "sleep"):
                self.assertEqual(self.run_load(cfg, con), 0)
            puts = statements_like(con.log, "PUT")
            self.assertEqual(len(puts), 3)
            self.assertIn("PARALLEL = 4", puts[0])
            self.assertIn("PARALLEL = 1", puts[-1])
            self.assertIn("COMMIT", con.log)

    def test_row_count_mismatch_rolls_back(self):
        with tempfile.TemporaryDirectory() as root:
            cfg, _name = setup(root)
            con = FakeCon()
            con.rows = 1
            with self.assertRaises(RuntimeError):
                self.run_load(cfg, con)
            self.assertIn("ROLLBACK", con.log)
            self.assertNotIn("COMMIT", con.log)

    def test_documents_are_uploaded_uncompressed_per_dataset_then_listed(self):
        with tempfile.TemporaryDirectory() as root:
            cfg, _name = setup(root)
            src = os.path.join(root, "src")
            os.makedirs(os.path.join(src, "Volve"))
            for rel in ("Volve/a.pdf", "Volve/b.html"):
                with open(os.path.join(src, rel), "w") as f:
                    f.write("x")
            cfg["source_root"] = src
            docs = [("volve", "d1.pdf", os.path.join(src, "Volve/a.pdf")), ("volve", "d2.html", os.path.join(src, "Volve/b.html")), ("nlog", "d3.pdf", os.path.join(src, "Volve/a.pdf"))]
            con = FakeCon()
            with mock.patch.object(ls, "document_files", return_value=docs):
                ls.documents(cfg, con)
            puts = statements_like(con.log, "PUT")
            self.assertEqual(len(puts), 2, "one PUT per dataset")
            self.assertTrue(all("AUTO_COMPRESS = FALSE" in p for p in puts), "documents must stay readable")
            self.assertIn("'@DB.DOCUMENTS.SOURCE_DOCUMENTS/volve/'", puts[1])
            self.assertEqual(con.log[-1], "ALTER STAGE DB.DOCUMENTS.SOURCE_DOCUMENTS REFRESH")
            self.assertTrue(os.path.exists(os.path.join(root, "documents", "volve", "d2.html")))

    def test_every_foreign_key_references_a_declared_key(self):
        plan = ls.key_plan()
        keys = {(p[2], tuple(p[3])) for p in plan if p[0] != "FOREIGN KEY"}
        fks = [p for p in plan if p[0] == "FOREIGN KEY"]
        self.assertTrue(fks)
        for _kind, name, _sf, _cols, parent, pcols in fks:
            self.assertIn((parent, tuple(pcols)), keys, name)
        self.assertEqual(len({p[1] for p in plan}), len(plan), "constraint names must be unique")

    def test_setup_creates_the_dbt_databases_dbt_cannot_create(self):
        ddl = ls.ddl_setup("DB", "S", ["SILVER", "GOLD_DEV"])
        for d in ("SILVER", "GOLD_DEV"):
            self.assertIn(f"CREATE DATABASE IF NOT EXISTS {d} ", ddl)

    def test_setup_creates_every_source_schema_and_the_document_stage(self):
        ddl = ls.ddl_setup("DB", "S")
        self.assertIn("CREATE STAGE IF NOT EXISTS DB.DOCUMENTS.SOURCE_DOCUMENTS DIRECTORY = (ENABLE = TRUE) ENCRYPTION = (TYPE = 'SNOWFLAKE_SSE')", ddl)
        for schema in ("CONTROL", "DOCUMENTS", "FRACFOCUS", "HFTS2", "NLOG", "RIG_OPERATIONS", "VOLVE"):
            self.assertIn(f"CREATE SCHEMA IF NOT EXISTS DB.{schema};", ddl)

    def test_sql_splitter_keeps_semicolons_in_strings(self):
        self.assertEqual(list(ls.statements("SELECT ';' ; SELECT 2;")), ["SELECT ';'", "SELECT 2"])

    def test_generated_ddl_covers_every_table(self):
        from oilgas.schemas import TABLES

        t = TABLES[TABLE]
        ddl = ls.ddl_table("DB", t)
        self.assertIn("CREATE TABLE IF NOT EXISTS DB.DOCUMENTS.SOURCE_ATTRIBUTION", ddl)
        self.assertNotIn("DEMO", ls.ddl_setup("DB", "S") + ddl)
        self.assertIn("LOAD_TASK_ID VARCHAR", ddl)
        self.assertNotIn("CREATE OR REPLACE", ls.ddl_setup("DB", "S"), "setup must never replace existing objects")
        # CURRENT_TIMESTAMP() returns TIMESTAMP_LTZ; Snowflake rejects it as the default of a TIMESTAMP_NTZ column.
        self.assertNotIn("TIMESTAMP_NTZ(3) DEFAULT CURRENT_TIMESTAMP", ls.ddl_setup("DB", "S"))


if __name__ == "__main__":
    unittest.main()
