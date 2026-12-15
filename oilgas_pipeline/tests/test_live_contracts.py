import unittest
import yaml
from ai.ci.semantic import Target, views
from ai.ci.render import render
from ops.native import project
from ops.limits import Budget
from datetime import datetime, timedelta, timezone
import tempfile
from pathlib import Path


class LiveContracts(unittest.TestCase):
    def test_analyst_and_citations(self):
        t = Target("DEV", "R0001")
        bundle = render(t)
        self.assertIn("s.is_placeholder AS s.is_placeholder", views(t)["SV07"]["ddl"])
        for path, body in bundle.items():
            if path.startswith("search/"):
                self.assertIn("'document=' || doc_id", body)
                self.assertIn("'location=' || location", body)
            if not path.endswith("agent_spec.yaml"):
                continue
            for tool in yaml.safe_load(body)["tool_resources"].values():
                if "semantic_view" in tool:
                    self.assertEqual(
                        tool["execution_environment"]["warehouse"],
                        "OILGAS_DEV_QUERY_WH",
                    )
                if "search_service" in tool:
                    self.assertEqual(tool["title_column"], "CITATION_TITLE")
                    self.assertEqual(tool["id_column"], "DOC_ID")

    def test_candidate_only_reads_git(self):
        from ai.release.package import template

        sql = template(
            "release/snapshot.sql",
            db="OILGAS_GOLD_DEV",
            rid="R0001",
            sha="a" * 40,
            files="'dbt/dbt_project.yml'",
        )
        self.assertNotIn("FETCH", sql.upper())
        self.assertIn("/commits/" + "a" * 40 + "/", sql)
        self.assertIn("COPY FILES INTO @OILGAS_GOLD_DEV.OPS.WORK_R0001", sql)

    def test_no_prod_comparison(self):
        t = Target("DEV", "R0001")
        self.assertEqual(len(project(t)), 5)
        with self.assertRaises(PermissionError):
            project(Target("PROD", "R0001"))

    def test_settlement_requires_inactive_services(self):
        class Monitor:
            role = "ACCOUNTADMIN"

            def rows(self, sql):
                if sql == "show warehouses":
                    return [
                        {
                            "resource_monitor": "OILGAS_V3_LIMIT",
                            "state": "SUSPENDED",
                            "auto_resume": "false",
                        }
                    ] * 4
                return [{"disabled": "false"}]

        with tempfile.TemporaryDirectory() as tmp:
            b = Budget(
                5, datetime.now(timezone.utc) + timedelta(days=1), Path(tmp) / "test.db"
            )
            b.reserve("historical", "warehouse", 1968)
            with self.assertRaises(PermissionError):
                b.reconcile_idle(Monitor())
            self.assertEqual(b.totals(), {"warehouse": 1968})
