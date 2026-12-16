import unittest
import yaml
from ai.ci.full import verified_queries
from ai.ci.semantic import Target, views
from ops.account import comparison
from ops.lab import PATHS, specs, views_for
from ops.native import project
from ops.verified_examples import EXAMPLES, compare, reference


class ReplacementDelivery(unittest.TestCase):
    def test_full_scope_and_bindings(self):
        t = Target("DEV", "R0007")
        resources = views(t)
        grants = "\n".join(comparison(t))
        self.assertEqual(len(resources), 18)
        for v in resources.values():
            for table in v["depends"]:
                self.assertIn("SELECT ON TABLE " + table + " TO ROLE", grants)
        self.assertEqual(len([k for k in project(t) if k.startswith("models/")]), 18)
        for path in PATHS:
            self.assertEqual(len(views_for(t, path)), 18)
            agents = specs(t, path)
            self.assertEqual(len(agents), 9)
            body = "\n".join(agents.values())
            for name in [v["name"] for v in resources.values()]:
                self.assertNotIn(name, body)
            self.assertIn(t.ai + ".OPERATIONS_DOC_SEARCH", body)
            self.assertIn("SEALED_R0007", body)
            mapping = yaml.safe_load(agents["VOLVE_AGENT"])["instructions"][
                "orchestration"
            ]
            self.assertIn("." + path + "_R0007.VOLVE_PRODUCTION", mapping)
        with self.assertRaises(PermissionError):
            specs(Target("PROD", "R0007"), "MANUAL")

    def test_reference_inventory(self):
        for release in ("R0007", "R0008"):
            t = Target("PROD", release)
            self.assertEqual(EXAMPLES.keys(), verified_queries(t).keys())
            self.assertEqual(23, len(EXAMPLES))
            for key in EXAMPLES:
                sql = reference(t, key)
                self.assertIn("MART_" + release + ".", sql)
                self.assertNotIn("SEMANTIC_VIEW", sql.upper())

    def test_mismatch_and_order(self):
        rows = [("A", 1, 4, 0.8), ("B", 1, 2, 2 / 3), ("C", 0, 0, None)]
        self.assertTrue(compare("SV01_2", rows, rows))
        for other in (
            [],
            rows[::-1],
            rows[:2],
            [rows[0], rows[0], rows[2]],
            [("A", 1, 4, 0.7), *rows[1:]],
        ):
            self.assertFalse(compare("SV01_2", rows, other))
