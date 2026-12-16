"""Boundary failures with synthetic receipts and no provider calls."""

from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import uuid4
import os

from ops.acceptance import generate
from ops.isolation import ROLES, verify_report, rest_denial
from ops.freshness import _publish
from ops.portal import PortalRun
from ai.evals.readback import history
from ai.ci.semantic import Target
from ai.control_plane.trust import read
from ai.release.snapshot import digest, canonical


class OperationalEvidence(TestCase):
    def test_redacted_coverage(self):
        with patch.dict(os.environ, OILGAS_VALIDATION_CATALOG="missing"):
            report = generate()
            self.assertEqual(os.environ["OILGAS_VALIDATION_CATALOG"], "missing")
        for key, n in (("primary", 60), ("comparison", 104)):
            rows = report[key]
            self.assertEqual(len({r["id"] for r in rows}), n)
            self.assertTrue(all(r["routes"] and r["entry"] for r in rows))
            self.assertNotIn(b'"question"', canonical(rows))
        self.assertFalse(report["runtime_verified"])
        self.assertEqual(
            {r["treatment"]["arm"] for r in report["comparison"]},
            {"E1", "E2", "E3", "E4", "E5", "E6", "ALT"},
        )
        for row in report["comparison"]:
            t = row["treatment"]
            if t["topology"] != "explicit":
                self.assertIn(row["entry"], t["agents"])
        self.assertTrue(all(row["treatment"] is None for row in report["primary"]))

    def test_server_cancel_records_actual_terminal_only(self):
        for terminal in (True, False):
            con = Mock()
            cursor = con.cursor.return_value
            q = str(uuid4())
            cursor.sfqid = q
            run = PortalRun(con)
            run.deadline = monotonic() + 1
            run.guard = Mock(side_effect=[None, TimeoutError])
            run.record = Mock()
            con.is_still_running.return_value = False
            con.get_query_status.return_value.name = "FAILED_WITH_ERROR"
            if not terminal:
                cursor.execute.side_effect = TimeoutError
            with self.assertRaises(TimeoutError):
                run.sql("select ai_complete(%s,%s)", params=("test", "synthetic"))
            cursor.execute.assert_called_once_with(
                "select system$cancel_query(%s)", (q,), timeout=5
            )
            cursor.get_results_from_sfqid.assert_not_called()
            self.assertEqual(
                run.record.call_args.args[0]["terminal"],
                "FAILED_WITH_ERROR" if terminal else None,
            )

    def test_monitor_immutable_history(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            path = root / "current"
            with patch.dict(
                os.environ, OILGAS_MONITOR_DIR=str(root), OILGAS_FRESHNESS=str(path)
            ):
                a = {"body": {"payload": {"seal": digest(1)}}}
                b = {"body": {"payload": {"seal": digest(2)}}}
                _publish("FRESHNESS", a)
                _publish("FRESHNESS", b)
                self.assertEqual(read(path), b)
                self.assertEqual(
                    read(root / (digest(a["body"]["payload"]) + ".state")), a
                )
                with self.assertRaises(PermissionError):
                    _publish("FRESHNESS", dict(a, signature="forged"))

    def test_identity_window_and_denial_evidence(self):
        target = Target("PROD", "R0099")
        query = str(uuid4())
        role = "OILGAS_VALIDATOR"
        now = datetime.now(timezone.utc).isoformat()
        trace = dict(
            authorization=[query], started=now, completed=now, query_tag="unit"
        )
        event = dict(trace=trace, result={}, role=role)
        row = [
            query,
            role,
            role + "_SVC",
            "SUCCESS",
            "unit",
            digest(1),
            "OILGAS_PROD_QUERY_WH",
            True,
            False,
            False,
        ]
        run = Mock()
        run.cur.sfqid = str(uuid4())

        def fetch(statement, params):
            statement % tuple(params)
            return Mock(fetchall=lambda: [row])

        run.sql.side_effect = fetch
        self.assertEqual(history(run, target, event)["ids"], {query: "access"})
        for index, bad in [(2, "wrong"), (3, "FAILED"), (4, "other"), (7, False)]:
            old = row[index]
            row[index] = bad
            with self.assertRaises(PermissionError):
                history(run, target, event)
            row[index] = old

    def test_direct_proof_must_be_unique_and_specific(self):
        tests = dict(control=("select 0", None), rest=("api", "message"))
        roles = {
            role: dict(
                identity=str(uuid4()),
                role=role,
                checks={
                    k: dict(
                        id=str(uuid4()),
                        resource=digest(t),
                        lease=uuid4().hex,
                        code=403 if k == "rest" else 3001,
                    )
                    for k, t in tests.items()
                },
            )
            for role in ROLES
        }
        scope = digest("sample")
        report = dict(scope=scope, roles=roles)
        verify_report(report, scope, tests)
        c = roles[ROLES[1]]["checks"]
        c["rest"]["code"] = 401
        with self.assertRaises(PermissionError):
            verify_report(report, scope, tests)
        c["rest"]["code"] = 403
        c["control"]["id"] = c["rest"]["id"]
        with self.assertRaises(PermissionError):
            verify_report(report, scope, tests)
        with self.assertRaises(PermissionError):
            rest_denial("example.org", "synthetic", "/api/v2/databases/DB", None)

    def test_withdraw_only_revoked_exact_graph(self):
        from ops.custody import CONSUMER, withdraw

        admin = Mock(role="ACCOUNTADMIN")
        graph = dict(release="R0099")
        for_current = "OILGAS_GOLD_PROD.AI_R0099"
        right = dict(
            name=for_current,
            granted_on="SCHEMA",
            privilege="USAGE",
            grantee_name=CONSUMER,
            grant_option=False,
        )
        other = dict(right, name=for_current + "0")
        journal = Mock()
        seal = digest("seal")
        with (
            patch(
                "ops.custody.permissions",
                return_value={("USAGE", "SCHEMA", for_current)},
            ),
            patch("ai.mcp.native.grants", return_value=set()),
            patch("ops.custody._held", return_value=set()),
        ):
            rows = admin.sql.return_value.fetchall
            rows.return_value = []
            with self.assertRaises(PermissionError):
                withdraw(admin, graph, journal)
            rows.return_value = [(seal,)]
            admin.rows.return_value = [dict(right, grant_option=True)]
            with self.assertRaises(PermissionError):
                withdraw(admin, graph, journal)
            journal.assert_not_called()
            admin.rows.side_effect = [[right, other], [other], [other], [other]]
            admin.cur.sfqid = "query"
            self.assertEqual(withdraw(admin, graph, journal), digest([seal, ["query"]]))
            self.assertEqual(withdraw(admin, graph, journal), digest([seal, []]))
            journal.assert_called_once_with(
                "REVOKE USAGE ON SCHEMA " + for_current + " FROM ROLE " + CONSUMER,
                "query",
            )

    def test_negative_semantic_probe_is_a_verified_example(self):
        from ops.isolation import matrix
        from ops.validation import example_queries

        t = Target("PROD", "R0099")
        probes = matrix(
            dict(
                release=t.release,
                master_version="VERSION$2",
                runtime=dict(model="synthetic"),
            ),
            dict(capabilities=dict(services=dict(knowledge=dict(name="test")))),
        )
        self.assertEqual(probes["semantic"], (example_queries(t)["SV01"], None))
