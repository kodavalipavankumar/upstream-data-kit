"""Execute migration read predicates on local synthetic rows, separate from Snowflake DDL proof."""

from datetime import datetime, timezone, timedelta
import re
import unittest
from unittest.mock import patch, Mock

import duckdb

from ai.control_plane.evidence import validate_revision
from ai.control_plane.deploy import install
from ai.release.snapshot import digest
from ops.session import script


class ReadViews(unittest.TestCase):
    def setUp(self):
        c = self.db = duckdb.connect()
        self.addCleanup(c.close)
        c.execute("""
        create table harness_policy(harness_hash varchar,release_digest varchar,revision integer,
          previous_hash varchar,control_hash varchar,serving_hash varchar,build_commit varchar,
          dispatch_hash varchar,approved_at timestamp,expires_at timestamp);
        create table current_revocations(object_hash varchar);
        create table data_snapshot_inventory(snapshot_hash varchar,frozen boolean);
        create table sealed_release_manifest(release_id varchar,digest varchar,definition struct(
          master_version varchar,environment varchar,release varchar,source varchar,corpus varchar,
          ready boolean,sealed boolean,dependencies varchar[],"commit" varchar,
          runtime struct(serving varchar,control varchar,build_commit varchar,policy varchar)));
        create table active_release(environment varchar,release_id varchar,digest varchar,endpoint varchar,pending_op varchar,verify_op varchar,verify_by timestamp);
        create table validation_attestation as select release_id,digest,definition as observed_definition,
           ''::varchar as actor,''::varchar as harness_hash,''::varchar as evidence_hash,1 as revision,
           ''::varchar as previous_hash,''::varchar as primary_hash,current_timestamp as recorded_at,current_timestamp as expires_at from sealed_release_manifest;
        create table route_smoke(operation_id varchar,digest varchar,evidence_hash varchar,lane varchar,actor varchar);
        create table caller_policy(account_locator varchar,principal varchar,role_name varchar,tenant_id varchar,
            scope_name varchar,lane varchar,release_digest varchar,policy_hash varchar,expires_at timestamp);
        create table route_authorizations(operation_id varchar,expires_at timestamp);
        create table release_operations(operation_id varchar,request_digest varchar,phase varchar);
        create macro equal_null(x,y) as (x is not distinct from y);
        create macro try_to_number(s) as try_cast(s as int);
        insert into data_snapshot_inventory values (repeat('a',64),true);
        """)
        for number in [9, 10]:
            release = f"R{number:04}"
            seal = digest(release)
            commit = seal[:40]
            c.execute(
                """
            insert into sealed_release_manifest values (?,?,{'master_version':'VERSION$2','environment':'PROD','release':?,
              'source':repeat('a',64),'corpus':repeat('d',64),'ready':true,'sealed':true,
              'dependencies':['snapshot','service'],'commit':?,'runtime':{'serving':?,'control':?,'build_commit':?}})
            """,
                [
                    release,
                    seal,
                    release,
                    commit,
                    digest(["serving", release]),
                    digest(["control", release]),
                    commit,
                ],
            )
            c.execute(
                """
            insert into harness_policy values (?,?,1,null,?,?,?,?,current_timestamp-interval '1 day',current_timestamp+interval '2 days')
            """,
                [
                    digest(["policy", release]),
                    seal,
                    digest(["control", release]),
                    digest(["serving", release]),
                    commit,
                    digest(["dispatch", release]),
                ],
            )
            c.execute(
                """
            insert into validation_attestation select release_id,digest,definition,'OILGAS_VALIDATOR_SVC',?,?,1,null,?,
              current_timestamp,current_timestamp+interval '1 day' from sealed_release_manifest where release_id=?
            """,
                [
                    digest(["policy", release]),
                    digest(["evidence", release]),
                    digest(["primary", release]),
                    release,
                ],
            )
        # Translate only dialect syntax. Secure view filters come from the shipped migration.
        script(self, "ops/serving.sql")
        c.execute(
            "insert into active_release select 'PROD',release_id,digest,endpoint,null,null,null from eligible_release where release_id='R0009'"
        )

    def sql(self, stmt, label=None):
        if not stmt.strip().startswith("CREATE OR REPLACE SECURE VIEW"):
            return
        sql = stmt.replace(
            "CREATE OR REPLACE SECURE VIEW", "CREATE OR REPLACE VIEW"
        ).replace(" COPY GRANTS", "")
        sql = re.sub(r"(?<=[a-z]):(?=[a-z])", ".", sql).replace(
            "OILGAS_OPS.CONTROL_PLANE.", ""
        )
        sql = (
            sql.replace("current_timestamp()", "current_timestamp")
            .replace("array_size(", "array_length(")
            .replace("regexp_like(", "regexp_full_match(")
        )
        sql = sql.replace(
            "array_contains(to_variant(r.object_hash),m.definition.dependencies::array)",
            "array_contains(m.definition.dependencies,r.object_hash)",
        )
        sql = (
            sql.replace("current_user()", "'OILGAS_PROD_CONSUMER_SVC'")
            .replace("current_role()", "'OILGAS_PROD_CONSUMER'")
            .replace("current_account()", "'fixture'")
        )
        self.db.execute(sql)

    def visible(self, table="eligible_release"):
        return [
            r[0]
            for r in self.db.execute(
                "select release_id from " + table + " order by 1"
            ).fetchall()
        ]

    def test_retained_eligible_versions_and_revocation_isolation(self):
        self.assertEqual(self.visible(), ["R0009", "R0010"])
        for stmt in (
            "update harness_policy set serving_hash='wrong' where release_digest=(select digest from active_release)",
            "insert into harness_policy select * from harness_policy where release_digest=(select digest from active_release)",
            "insert into current_revocations select dispatch_hash from harness_policy where release_digest=(select digest from active_release)",
            "insert into current_revocations select harness_hash from harness_policy where release_digest=(select digest from active_release)",
            "update validation_attestation set actor='builder' where release_id='R0009'",
            "update validation_attestation set expires_at=current_timestamp where release_id='R0009'",
            "insert into validation_attestation select * from validation_attestation where release_id='R0009'",
        ):
            with self.subTest(stmt=stmt):
                self.db.execute("begin")
                self.db.execute(stmt)
                self.assertEqual(self.visible(), ["R0010"])
                self.db.execute("rollback")

    def test_renewal_requires_predecessor_and_fresh_evidence(self):
        c = self.db
        old = digest(["evidence", "R0009"])
        c.execute(
            "update validation_attestation set expires_at=current_timestamp-interval '1 minute' where release_id='R0009'"
        )
        c.execute(
            "insert into harness_policy select * replace(2 as revision,? as previous_hash,? as dispatch_hash) from harness_policy where release_digest=?",
            [old, digest("renew"), digest("R0009")],
        )
        self.assertEqual(self.visible(), ["R0010"])
        c.execute(
            """insert into validation_attestation select * replace(2 as revision,? as previous_hash,? as primary_hash,? as evidence_hash,
            current_timestamp+interval '1 day' as expires_at) from validation_attestation where release_id='R0009'""",
            [old, digest("fresh"), digest("next")],
        )
        self.assertEqual(self.visible(), ["R0009", "R0010"])
        c.execute(
            "update validation_attestation set previous_hash='forged' where revision=2"
        )
        self.assertEqual(self.visible(), ["R0010"])

    def test_tentative_and_quarantined_cutovers_serve_nothing(self):
        c = self.db
        self.assertEqual(self.visible("consumer_route"), ["R0009"])
        c.execute("update active_release set pending_op='x'")
        self.assertFalse(self.visible("consumer_route"))
        self.assertFalse(self.visible("canary_route"))
        c.execute(
            "insert into route_authorizations values('x',current_timestamp+interval '1 day')"
        )
        c.execute(
            "insert into release_operations select 'x',digest,'COMMIT' from active_release"
        )
        self.assertEqual(self.visible("canary_route"), ["R0009"])
        c.execute(
            "update active_release set pending_op=null,verify_op='x',verify_by=current_timestamp-interval '1 minute'"
        )
        self.assertFalse(self.visible("consumer_route"))
        c.execute("update active_release set verify_op=null,verify_by=null")
        c.execute("insert into current_revocations select digest from active_release")
        self.assertFalse(self.visible("consumer_route"))


class Recovery(unittest.TestCase):
    def test_revision_validation(self):
        now = datetime.now(timezone.utc)
        actor = "OILGAS_VALIDATOR_SVC"
        row = (
            "seal",
            "policy",
            1,
            "proof1",
            "data1",
            None,
            actor,
            now - timedelta(seconds=1),
        )
        ident = (2, "proof1", "policy", "seal", "data2", "proof2")
        new = (
            "seal",
            "policy",
            2,
            "proof2",
            "data2",
            "proof1",
            actor,
            now + timedelta(minutes=1),
        )
        self.assertTrue(validate_revision([row], *ident))
        self.assertFalse(validate_revision([row, new], *ident))
        for rows in ([], [new], [row, new, new], [row, (*new[:6], "builder", new[-1])]):
            with self.assertRaises(PermissionError):
                validate_revision(rows, *ident)
        with self.assertRaises(PermissionError):
            validate_revision([row], *ident[:-1], "proof1")

    def test_migration_stops_on_pending_and_runs_twice_without_legacy_install(self):
        run = Mock()

        def response(query):
            if "active_release" in query.lower():
                return Mock(fetchall=lambda: [(None, None, None, None)])
            return Mock(fetchall=lambda: [])

        run.sql.side_effect = response
        run.rows.side_effect = (
            lambda s: [{"owner": "OILGAS_RELEASE_OWNER"}]
            if s.startswith("show tables")
            else []
        )
        with (
            patch("ai.control_plane.deploy._owner"),
            patch("ai.control_plane.deploy.script") as run_script,
        ):
            self.assertEqual(install(run), install(run))
            self.assertEqual(
                [call.args[1] for call in run_script.call_args_list],
                ["ai/control_plane/install.sql", "ops/serving.sql"] * 2,
            )
            run.sql.side_effect = lambda s: Mock(
                fetchall=lambda: [("R0009", "a", "endpoint", "pending")]
            )
            with self.assertRaises(PermissionError):
                install(run)
