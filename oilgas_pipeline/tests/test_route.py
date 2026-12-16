"""Exercise only the read-path predicates against DuckDB. No live procedure claim."""

import re
from unittest import TestCase
import duckdb
from ops.session import script


class Router(TestCase):
    def setUp(self):
        self.ddl = []
        script(self, "ops/route.sql")
        self.c = duckdb.connect()
        self.addCleanup(self.c.close)
        self.c.execute("""
            create table active_release(environment varchar, release_id varchar,digest varchar,endpoint varchar,pending_op varchar);
            create table harness_policy(harness_hash varchar);
            create table current_revocations(object_hash varchar);
            create table data_snapshot_inventory(snapshot_hash varchar,frozen boolean);
            create table validation_attestation(release_id varchar,digest varchar,harness_hash varchar,evidence_hash varchar,recorded_at date);
            create table sealed_release_manifest(release_id varchar,digest varchar,definition struct(
              master_version varchar, environment varchar, release varchar,source varchar,corpus varchar,ready boolean,sealed boolean,dependencies varchar[]));
            insert into harness_policy values(repeat('c',64));
            insert into sealed_release_manifest values ('R0007',repeat('d',64),
               {'master_version':'VERSION$2','environment':'PROD','release':'R0007','source':repeat('a',64),
               'corpus': repeat('b',64),'ready':true,'sealed':true,'dependencies':['stage','search','reference']});
            insert into data_snapshot_inventory values (repeat('a',64),true);
            insert into validation_attestation values ('R0007',repeat('d',64),repeat('c',64),repeat('e',64),current_date);
            alter table validation_attestation add column observed_definition struct(
              master_version varchar, environment varchar, release varchar,source varchar,corpus varchar,ready boolean,sealed boolean,dependencies varchar[]);
            update validation_attestation set observed_definition=(select definition from sealed_release_manifest);
            insert into active_release values ('PROD','R0007',repeat('d',64),
                'OILGAS_GOLD_PROD.AI_R0007.MASTER_ORCHESTRATOR!VERSION$2',null)
        """)
        for stmt in self.ddl:
            if stmt.startswith("CREATE SECURE VIEW"):
                sql = stmt.replace("CREATE SECURE VIEW", "CREATE VIEW").replace(
                    "OILGAS_OPS.CONTROL_PLANE.", ""
                )
                sql = (
                    sql.replace("definition:", "definition.")
                    .replace("::array", "")
                    .replace("regexp_like", "regexp_full_match")
                )
                sql = sql.replace("array_size(", "array_length(").replace(
                    "array_contains(to_variant(r.object_hash),m.definition.dependencies)",
                    "array_contains(m.definition.dependencies,r.object_hash)",
                )
                self.c.execute(sql)

    def sql(self, stmt, label):
        self.ddl.append(stmt.strip())

    def count(self):
        return self.c.execute("select count(*) from consumer_route").fetchone()[0]

    def test_disqualified_release(self):
        for table in (
            "active_release",
            "validation_attestation",
            "sealed_release_manifest",
        ):
            self.c.execute("update " + table + " set release_id='R0001'")
        self.c.execute(
            "update sealed_release_manifest set definition=struct_update(definition, release:='R0001')"
        )
        self.c.execute(
            "update validation_attestation set observed_definition=(select definition from sealed_release_manifest)"
        )
        self.c.execute(
            "update active_release set endpoint=replace(endpoint,'R0007','R0001')"
        )
        self.assertEqual(self.count(), 0)

    def test_failed_seal(self):
        for table in (
            "active_release",
            "validation_attestation",
            "sealed_release_manifest",
        ):
            self.c.execute("update " + table + " set release_id='R0002'")
        self.c.execute(
            "update sealed_release_manifest set definition=struct_update(definition, release:='R0002')"
        )
        self.c.execute(
            "update validation_attestation set observed_definition=(select definition from sealed_release_manifest)"
        )
        self.c.execute(
            "update active_release set endpoint=replace(endpoint,'R0007','R0002')"
        )
        self.assertEqual(self.count(), 0)

    def test_revoked(self):
        self.assertEqual(self.count(), 1)
        for value in ["a" * 64, "b" * 64, "d" * 64, "reference", "stage", "search"]:
            self.c.execute("begin")
            self.c.execute("insert into current_revocations values (?)", [value])
            self.assertEqual(self.count(), 0)
            self.c.execute("rollback")

    def test_invalid(self):
        for stmt in [
            "update data_snapshot_inventory set frozen=false",
            "insert into data_snapshot_inventory select * from data_snapshot_inventory",
            "update validation_attestation set observed_definition=null",
            "update sealed_release_manifest set definition=struct_update(definition,dependencies:=['forged'])",
            "insert into active_release values ('PROD',null,null,null,'pending')",
            "update harness_policy set harness_hash='wrong'",
            "update active_release set pending_op='pending'",
            "update active_release set endpoint='foreign'",
            "update validation_attestation set evidence_hash=null",
            "insert into active_release select * from active_release",
            "insert into harness_policy select * from harness_policy",
            "insert into sealed_release_manifest select * from sealed_release_manifest",
            "insert into validation_attestation select * from validation_attestation",
            "delete from validation_attestation",
            "update sealed_release_manifest set definition=struct_update(definition,master_version:='VERSION$1')",
            "update sealed_release_manifest set definition=struct_update(definition,environment:='DEV')",
            "update sealed_release_manifest set definition=struct_update(definition,ready:=false)",
        ]:
            with self.subTest(stmt=stmt):
                self.c.execute("begin")
                try:
                    self.c.execute(stmt)
                    self.assertEqual(self.count(), 0)
                finally:
                    self.c.execute("rollback")

    def test_static_procedure(self):
        procedures = [s for s in self.ddl if s.startswith("CREATE PROCEDURE")]
        self.assertEqual(len(procedures), 1)
        p = procedures[0].upper()
        self.assertFalse(re.search("EXECUTE IMMEDIATE|GRANT |ALTER AGENT", p))
        self.assertIn("BEGIN TRANSACTION", p)
        self.assertIn("ROLLBACK;", p)
        self.assertEqual(p.count("SQLROWCOUNT"), 3)
        self.assertIn("REQUEST_DIGEST=:NEXT_DIGEST", p)
