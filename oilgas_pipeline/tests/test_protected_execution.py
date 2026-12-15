import copy
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock
from ai.evals.integration import fixture_plan
from ai.orchestration.planning import validate_plan
from ai.orchestration.explicit import ALLOWED
from ai.release.snapshot import digest
from ai.ci.semantic import Target
from ops.experiments import verify_seal
from ops.fingerprints import table_identity


class ProtectedExecution(TestCase):
    def test_plan_boundaries(self):
        tasks = fixture_plan("VOLVE_AGENT", "DOCUMENTS_AGENT")(
            "r", "q", ALLOWED, 3, None, None
        )
        self.assertEqual(
            validate_plan(tasks, "r", ALLOWED, 3).tasks[1].dependencies, ("t0",)
        )
        for field, value in (
            ("id", "t1"),
            ("dependencies", ["t1"]),
            ("agent", "UNKNOWN"),
            ("condition", "on_missing"),
            ("retry", "forever"),
            ("sql", "select 1"),
            ("inputs", ["binding"]),
        ):
            bad = copy.deepcopy(tasks)
            bad["tasks"][0][field] = value
            if field == "condition":
                bad["tasks"][1][field] = value
            if field == "dependencies":
                bad["tasks"][0]["inputs"].append("prior_evidence")
            with self.assertRaises(ValueError):
                validate_plan(bad, "r", ALLOWED, 3)
        for allowed, remaining, request in (
            (ALLOWED, 1, "r"),
            ({"VOLVE_AGENT"}, 3, "r"),
            (ALLOWED, 3, "tamper"),
        ):
            with self.assertRaises(ValueError):
                validate_plan(tasks, request, allowed, remaining)

    def test_ownership_and_seal(self):
        v = {"MASTER_ORCHESTRATOR": "VERSION$4"}
        inventory = {"versions": v, "grants": "v1"}
        item = dict(
            inventory=digest(inventory),
            release="R0004",
            environment="PROD",
            sealed=True,
            ready=True,
            source="d",
            corpus="c",
            dependencies=["q"],
            master_version="VERSION$4",
        )
        obj = dict(digest=digest(item), inventory=inventory)
        r = Mock(role="OILGAS_RELEASE_OWNER", cur=SimpleNamespace(sfqid="q1"))
        r.sql.return_value.fetchall.return_value = [(obj["digest"], item)]
        r.sql.return_value.fetchone.return_value = (1,)
        t = Target("PROD", "R0004")
        self.assertEqual(verify_seal(r, t, v, obj)["manifest"], obj["digest"])
        for failure in (dict(inventory=dict(inventory, grants="v2")), dict(digest="x")):
            with self.assertRaises(PermissionError):
                verify_seal(r, t, v, dict(obj, **failure))
        r.sql.return_value.fetchone.return_value = (0,)
        with self.assertRaises(PermissionError):
            verify_seal(r, t, v, obj)
        r.role = "OILGAS_PROD_DEPLOY"
        with self.assertRaises(PermissionError):
            verify_seal(r, t, v, obj)

    def test_partition_multiplicity(self):
        t = "OILGAS_GOLD_PROD.MART_R0004.FACT"
        r = Mock(role="OILGAS_VALIDATOR")
        r.rows.return_value = [
            {"kind": "COLUMN", "name": "A", "type": "INT", "null?": "Y"}
        ]
        r.sql.return_value.fetchall.return_value = [("001", 1, "e" * 64)]
        a = table_identity(r, t)
        r.sql.return_value.fetchall.return_value = [("001", 2, "e" * 64)]
        self.assertNotEqual(a["identity"], table_identity(r, t)["identity"])
        for name in (t + "--", t.replace("PROD", "DEV"), t.replace("R0004", "R0001")):
            with self.assertRaises(PermissionError):
                table_identity(r, name)
