from datetime import date
from unittest import TestCase
from ai.orchestration.analytics import request, peers
from ai.client import Snowflake
from ai.ci.semantic import Target
from ai.knowledge.catalog import Resolver


class Context(TestCase):
    def test_analyst_input(self):
        t = Target("DEV", "R0001")
        client = Snowflake("example.snowflakecomputing.com", "test", t)
        client.post = lambda path, data: (path, data)
        path, payload = request(
            client,
            "Reported NPT",
            {"structured"},
            resolver=Resolver(t, lab=True),
            domain="drilling",
            phrases=["reported NPT"],
            as_of=date(2026, 12, 14),
        )
        self.assertEqual(path, "cortex/analyst/message")
        self.assertIn(
            "reported_interruption_hours", payload["messages"][0]["content"][0]["text"]
        )
        self.assertTrue(payload["semantic_view"].endswith("VOLVE_DRILLING_ACTIVITY_SV"))
        with self.assertRaises(PermissionError):
            request(client, "anything", set(), logical="SV01")

    def test_peers(self):
        row = dict(
            well="A",
            cohort="pad",
            window="2019",
            unit="gal/stage",
            definition="published",
            coverage="complete",
            status="MATCHED",
            value=50,
        )
        b = dict(row, well="B", value=45)
        c = dict(row, well="C", value=60)
        self.assertIsNone(peers(row, [b]))
        self.assertIsNone(peers(row, [b, dict(c, unit="m3/stage")]))
        self.assertEqual(peers(row, [b, c])["below"], 1)
        for v in (-1, float("nan"), float("inf"), True, "30"):
            self.assertIsNone(peers(dict(row, value=v), [b, c]))
            self.assertIsNone(peers(row, [b, dict(c, value=v)]))
