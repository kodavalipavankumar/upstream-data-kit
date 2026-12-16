import unittest
from unittest.mock import patch
from types import SimpleNamespace
from ops.custody import handoff, BUILDER, OWNER
from ops.account import control_grants
from ai.release.archive import allow_stage_read


def grant(k, n, p="OWNERSHIP"):
    return dict(granted_on=k, name=n, privilege=p)


class Custody(unittest.TestCase):
    def setUp(self):
        self.stage = "OILGAS_GOLD_PROD.OPS.SEALED_R0007"
        self.owner = [grant("STAGE", self.stage)]
        self.builder = []
        for k, n in dict(
            TABLE=36,
            VIEW=22,
            SEMANTIC_VIEW=18,
            CORTEX_AGENT=7,
            CORTEX_SEARCH_SERVICE=3,
            PROCEDURE=6,
            FUNCTION=2,
            STAGE=1,
        ).items():
            for i in range(n):
                self.builder.append(
                    grant(k, f"OILGAS_GOLD_PROD.S{i % 10}_R0007.{k}_{i}")
                )
        self.graph = dict(
            release="R0007",
            environment="PROD",
            agents=list(range(7)),
            order=[a["name"] for a in self.builder],
        )

    def test_only_unfinished_ownership_moves_and_no_scope_escape(self):
        seen = handoff(self.graph, self.builder[4:], self.owner + self.builder[:4])
        self.assertEqual(sum(x.startswith("GRANT OWNERSHIP") for x in seen), 91)
        self.assertTrue(
            all(
                x.endswith(OWNER) or x.endswith(OWNER + " COPY CURRENT GRANTS")
                for x in seen
            )
        )
        with self.assertRaises(ValueError):
            handoff(self.graph, self.builder[1:], self.owner)
        with self.assertRaises(PermissionError):
            handoff(dict(self.graph, release="R0002"), self.builder, self.owner)
        with self.assertRaises(PermissionError):
            handoff(
                self.graph,
                self.builder + [grant("STAGE", self.stage, "WRITE")],
                self.owner,
            )
        with self.assertRaises(ValueError):
            handoff(
                self.graph,
                self.builder + [grant("TABLE", "OILGAS_GOLD_PROD.AI_R0007.UNEXPECTED")],
                self.owner,
            )
        self.assertNotIn(BUILDER, " ".join(seen))

    def test_managed_grants(self):
        statements = [
            s for s in control_grants() if s.endswith("OILGAS_PROD_CONSUMER;")
        ]
        self.assertEqual(len(statements), 5)
        self.assertEqual(
            sum("SELECT ON VIEW" in s and ".CANARY_ROUTE " in s for s in statements), 1
        )
        self.assertEqual(
            sum("SELECT ON VIEW" in s and ".CONSUMER_ROUTE " in s for s in statements),
            1,
        )
        self.assertTrue(
            any("USAGE ON WAREHOUSE OILGAS_PROD_QUERY_WH" in s for s in statements)
        )
        self.assertFalse(any("ON TABLE" in s or "CREATE" in s for s in statements))
        proof = dict(stage=self.stage, copy="query")
        manifest = dict(environment="PROD", release="R0007")
        with self.assertRaises(PermissionError):
            allow_stage_read(SimpleNamespace(role=BUILDER), None, manifest, proof)
        with patch("ai.release.archive.inspect", return_value={}):
            with self.assertRaises(PermissionError):
                allow_stage_read(
                    SimpleNamespace(role="ACCOUNTADMIN", rows=lambda _: []),
                    None,
                    manifest,
                    proof,
                )
