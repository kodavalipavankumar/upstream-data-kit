from datetime import datetime, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from ops.observe import telemetry
from ops.usage import agents, alerts, correlate, poll, rollup, summarize


class UsageTests(unittest.TestCase):
    def setUp(self):
        call = dict(request_id="sub", service_type="cortex_agents", model="m")
        self.meter = dict(
            request_id="r",
            agent_database_name="OILGAS_GOLD_PROD",
            agent_schema_name="AI_R0009",
            agent_name="AGENT",
            role_name="reader",
            token_credits="0.01",
            tokens_granular=[dict(call, input=5, output=4)],
            credits_granular=[dict(call, input="0.01", output=0)],
            thread_id="10",
        )
        self.trace = dict(
            id="x",
            release="R0009",
            model="m",
            elapsed_ms=10,
            calls=1,
            status="OK",
            prompt="private payload",
            raw="private content",
        )
        self.receipt = dict(
            request_id="r",
            version="VERSION$3",
            query="outer",
            environment="PROD",
            agent="AGENT",
            tools=[
                dict(
                    name="sql",
                    status="success",
                    queries=[dict(id="sql", text="private payload")],
                )
            ],
            message_id="9",
            thread_id="10",
        )
        self.event = telemetry(
            dict(
                trace=self.trace,
                result=dict(receipts={"id": self.receipt}),
                principal="a" * 64,
                role="reader",
            )
        )
        self.join = dict(
            meters=[self.meter],
            spans=[
                dict(
                    request_id="r",
                    trace_id="t",
                    version_name="VERSION$3",
                    principal_role="reader",
                    sql_id="sql",
                    status="success",
                )
            ],
            queries=[
                dict(query_id=i, role_name="reader", execution_status="SUCCESS")
                for i in ("outer", "sql")
            ],
            messages=[dict(request_id="r", thread_id=10, message_id=9)],
            verdict="PASS",
        )

    def test_no_raw_payload_or_unscored_success(self):
        self.assertNotIn("private", json.dumps(self.event))
        with self.assertRaises(ValueError):
            telemetry(self.trace, principal="private")
        out = telemetry(self.trace, principal="private", key=b"x" * 32)
        self.assertNotIn("private", json.dumps(out))
        self.assertEqual(self.event["outcome"], "UNKNOWN")
        for key in ("meters", "spans", "queries", "messages"):
            result = correlate(self.event, **dict(self.join, **{key: []}))
            self.assertEqual(result["outcome"], "UNKNOWN")
            self.assertIsNone(result["credits"])
        wrong = dict(self.meter, role_name="other")
        with self.assertRaises(ValueError):
            correlate(self.event, **dict(self.join, meters=[wrong, self.meter]))
        result = correlate(self.event, **dict(self.join, meters=[wrong]))
        self.assertIn("usage", result["missing"])

    def test_join_and_statistics(self):
        result = correlate(self.event, **self.join)
        self.assertEqual(result["outcome"], "PASS")
        stats = summarize([result])
        self.assertEqual(stats["R0009"]["p99"], 10)
        self.assertEqual(stats["R0009"]["model_calls"], 1)
        self.assertEqual(
            len(alerts([dict(result, elapsed_ms=12, credits=2)], [result])), 2
        )
        pending = dict(result, missing=["spans"], credits=None, outcome="UNKNOWN")
        fetch = Mock(side_effect=[pending, result])
        hold = Mock()
        hold.remaining.return_value = 60
        with patch("time.sleep"):
            self.assertEqual(poll(fetch, hold=hold, timeout=10, interval=2), result)
        self.assertEqual(hold.check.call_count, 2)

    def test_nested_duplicate_unknown_missing_and_unmatched(self):
        self.assertEqual(agents([])["state"], "UNKNOWN")
        self.assertEqual(
            agents([dict(self.meter, credits_granular=None)])["state"], "UNKNOWN"
        )
        self.assertIsNone(agents([self.meter])["cache_read"])
        orphan = dict(self.meter, request_id="child", parent_request_id="r")
        self.assertEqual(agents([orphan])["pending_roots"], 1)
        result = agents([self.meter, orphan])
        self.assertEqual(str(result["attributed"]), "0.01")
        self.assertEqual(result["state"], "PENDING")

    def test_revisions_and_conflicts(self):
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)

            def write(i, suffix, rows):
                doc = dict(
                    query=f"00000000-0000-0000-0000-{suffix:012d}",
                    rows=rows,
                    observed_at=datetime(2026, 1, i, tzinfo=timezone.utc).isoformat(),
                )
                (folder / f"meter-{suffix}.json").write_text(json.dumps(doc))

            self.assertEqual(rollup(folder)["state"], "INCOMPLETE")
            row = dict(
                usage_date="2026-01-01", service_type="CORTEX_AGENTS", billed="1"
            )
            write(2, 0, [row])
            write(1, 1, [dict(row, billed="0")])
            write(3, 2, [dict(row, billed="2")])
            write(3, 3, [self.meter, self.meter])
            write(3, 4, [dict(row, service_type="SNOWFLAKE_COWORK", billed="5")])
            out = rollup(folder)
            self.assertEqual(out["account_billed_credits"], 7)
            self.assertEqual(out["sources"]["agent"], 1)
            self.assertEqual(out["revisions"]["invoice"], 1)
            self.assertIsNone(out["posted_usd"])
            write(3, 5, [dict(row, billed="4")])
            with self.assertRaises(ValueError):
                rollup(folder)
