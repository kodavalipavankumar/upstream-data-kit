"""Synthetic joins exercise behavior only. No row here is operational evidence."""

from copy import deepcopy
from decimal import Decimal
import hashlib
import json
import unittest
from ai.release.snapshot import digest
from ops.observe import telemetry
from ops.usage import correlate, summarize


class Joined(unittest.TestCase):
    def setUp(self):
        self.start = "2026-01-01T00:00:00+00:00"
        self.end = "2026-01-01T00:01:00+00:00"
        tag = "OILGAS_API_test"
        principal = digest("test")
        core = dict(
            release="R0010",
            account="example",
            role="reader",
            model="m",
            environment="PROD",
            principal=principal,
        )
        planner = dict(
            core,
            type="planning",
            request="p",
            provider_request=None,
            query="plan",
            version="AI_COMPLETE",
        )
        task = dict(
            core,
            type="measurement",
            request="a",
            provider_request="actual",
            provider_parent=None,
            version="VERSION$3",
            agent="AGENT",
            query="agent",
            reference="ref",
            tools=[
                dict(
                    id="tool1",
                    name="system_execute_sql",
                    kind="sql",
                    status="success",
                    queries=["sql"],
                )
            ],
            queries=[
                dict(
                    query="sql",
                    sql=digest("select"),
                    rows=digest(["1"]),
                    history="history",
                    result_scan="scan",
                    view="view",
                    raw="private",
                )
            ],
        )
        self.raw = dict(
            principal=principal,
            role="reader",
            trace=dict(
                release=core["release"],
                id="local",
                model="m",
                elapsed_ms=24,
                calls=1,
                status="OK",
                query_tag=tag,
                started=self.start,
                completed=self.end,
                account="example",
                environment="PROD",
                seal=digest("target"),
                harness=digest("harness"),
                serving=digest("app"),
                control=digest("control"),
                authorization=["access"],
                prompt="private",
            ),
            result=dict(receipts=dict(selection=planner, metric=task)),
        )
        self.event = telemetry(self.raw)
        binding = dict(
            core,
            link=self.event["link"],
            started_at=self.start,
            finished_at=self.end,
            service_principal=principal,
            versions={"AGENT": "VERSION$3"},
        )
        binding.update(
            {k: self.event[k] for k in ("seal", "harness", "control", "serving")}
        )
        grain = dict(request_id="generation", service_type="cortex_agents", model="m")
        timing = dict(start_time=self.start, end_time=self.end)
        self.meter = dict(
            timing,
            request_id="actual",
            agent_name="AGENT",
            role_name="reader",
            token_credits="0.012",
            agent_database_name="OILGAS_GOLD_PROD",
            agent_schema_name="AI_R0010",
            tokens_granular=[dict(grain, input=12, cache_read_input=3, output=2)],
            credits_granular=[
                dict(grain, input="0.010", cache_read_input=0, output="0.002")
            ],
        )
        history = [
            dict(
                timing,
                query_id=q,
                role_name="reader",
                principal=principal,
                execution_status="SUCCESS",
                credits_attributed_compute="0.001",
                tag_hash=hashlib.sha256(tag.encode()).hexdigest(),
            )
            for q in ("access", "plan", "agent", "history", "scan", "ref", "sql")
        ]
        history[-1].update(
            sql_hash=digest("select"), rows_hash=digest(["1"]), semantic_view="view"
        )
        function = dict(
            timing,
            query_id="plan",
            model_name="m",
            principal_role="reader",
            function_name="AI_COMPLETE",
            warehouse_id=1,
            credits="0.003",
        )
        span = dict(
            request_id="actual",
            principal=principal,
            principal_role="reader",
            version_name="VERSION$3",
            trace_id="trace",
            tool_id="tool1",
            tool_name="system_execute_sql",
            sql_id="sql",
            status="success",
        )
        self.kw = dict(
            scope=binding,
            meters=[self.meter],
            spans=[span],
            queries=history,
            messages=[],
            functions=[function],
            prices=dict(CORTEX_AGENTS=2, WAREHOUSE_METERING=3, AI_FUNCTIONS=4),
            verdict="PASS",
        )

    def test_full_capture_and_authoritative_grain(self):
        self.assertNotIn("private", json.dumps(self.event))
        self.assertEqual(self.event["executions"][1]["request_id"], "actual")
        for name in ("queries", "meters", "functions", "spans"):
            self.kw[name] *= 2
        result = correlate(self.event, **self.kw)
        self.assertEqual(result["missing"], [])
        self.assertEqual(result["model_calls"], 2)
        self.assertEqual(result["credits"], Decimal(".022"))
        self.assertEqual(result["currency_amount"], Decimal(".057"))
        self.assertEqual(result["provider_tokens"]["cache_read_input"], 3)
        self.assertEqual(result["provider_requests"], ["actual"])
        self.assertEqual(summarize([result])["R0010"]["per_correct"], Decimal(".022"))
        self.assertTrue(all(x is None for x in result["cache_classes"].values()))

    def test_pending_lag_unknown_identity_conflict_and_malformed(self):
        for field in ("prices", "meters", "functions", "spans", "queries"):
            kw = deepcopy(self.kw)
            kw[field].clear()
            result = correlate(self.event, **kw)
            self.assertEqual(result["outcome"], "UNKNOWN", field)
            self.assertIsNone(result["credits"])
        for field, key in (
            ("meters", "role_name"),
            ("queries", "principal"),
            ("queries", "sql_hash"),
            ("queries", "rows_hash"),
            ("queries", "semantic_view"),
            ("queries", "parent_query_id"),
            ("queries", "tag_hash"),
            ("functions", "model_name"),
            ("spans", "version_name"),
            ("spans", "tool_id"),
        ):
            kw = deepcopy(self.kw)
            kw[field][-1][key] = "detached"
            self.assertEqual(correlate(self.event, **kw)["outcome"], "UNKNOWN", key)
        kw = deepcopy(self.kw)
        kw["meters"][0]["tokens_granular"][0]["model"] = "other"
        kw["meters"][0]["credits_granular"][0]["model"] = "other"
        self.assertIn("native model", correlate(self.event, **kw)["missing"])
        self.kw["functions"].append(dict(self.kw["functions"][0], credits=0.99))
        with self.assertRaises(ValueError):
            correlate(self.event, **self.kw)
        del self.kw["functions"][-1]
        self.raw["result"]["receipts"]["metric"]["provider_request"] = None
        changed = telemetry(self.raw)
        self.assertIsNone(changed["executions"][1]["request_id"])
        self.assertIn("identity", correlate(changed, **self.kw)["missing"])

    def test_children_must_exist_and_match_parent(self):
        child = self.raw["result"]["receipts"]["metric"]
        child.update(
            provider_parent="router",
            router=dict(
                agent="MASTER",
                version="VERSION$4",
                provider_request="router",
                model="m",
                query="agent",
                tools=[
                    dict(
                        id="route", name="specialists", kind="router", status="success"
                    )
                ],
            ),
        )
        event = telemetry(self.raw)
        scope = self.kw["scope"]
        scope["versions"]["MASTER"] = "VERSION$4"
        scope["link"] = event["link"]
        self.meter["parent_request_id"] = "router"
        self.assertEqual(correlate(event, **self.kw)["outcome"], "UNKNOWN")
        parent = deepcopy(self.meter)
        parent.update(request_id="router", agent_name="MASTER", parent_request_id=None)
        for f in ("tokens_granular", "credits_granular"):
            parent[f][0]["request_id"] = "root-call"
        self.kw["meters"].append(parent)
        self.kw["spans"].append(
            dict(
                self.kw["spans"][0],
                request_id="router",
                sql_id=None,
                tool_id="route",
                tool_name="specialists",
                version_name="VERSION$4",
            )
        )
        answer = correlate(event, **self.kw)
        self.assertEqual(answer["missing"], [])
        self.assertEqual(answer["credits"], Decimal(".034"))
        parent["role_name"] = "other"
        self.assertIn("usage", correlate(event, **self.kw)["missing"])

    def test_recover_only_independently_linked_provider_id(self):
        self.raw["result"]["receipts"]["metric"]["provider_request"] = None
        event = telemetry(self.raw)
        self.kw["scope"]["link"] = event["link"]
        span = dict(
            self.kw["spans"][0],
            event_name="CORTEX_AGENT_REQUEST",
            agent_name="AGENT",
            query_id="agent",
            client_metadata={"request": "a"},
        )
        self.kw["spans"].append(span)
        out = correlate(event, **self.kw)
        self.assertEqual(out["provider_requests"], ["actual"])
        self.assertEqual(out["missing"], [])
        span["client_metadata"]["request"] = "wrong"
        self.assertEqual(correlate(event, **self.kw)["outcome"], "UNKNOWN")
        span["client_metadata"]["request"] = "a"
        self.kw["spans"].append(dict(span, request_id="other"))
        self.assertEqual(correlate(event, **self.kw)["outcome"], "UNKNOWN")

    def test_rates_and_disjoint_cold_warm_controls(self):
        from ops.usage import verified_rates, matched_cache

        sample = dict(
            prices={"CORTEX_AGENTS": "2"},
            rate_classes={"CORTEX_AGENTS": "AI_SERVICES"},
            rate_rows=[
                dict(
                    date="2026-01-01",
                    service_type="AI_SERVICES",
                    currency="USD",
                    effective_rate=2,
                    rating_type="COMPUTE",
                )
            ],
        )
        self.assertEqual(verified_rates(sample, self.start), {"CORTEX_AGENTS": 2})
        sample["rate_rows"].append(dict(sample["rate_rows"][0], effective_rate="5"))
        with self.assertRaises(ValueError):
            verified_rates(sample, self.start)
        cold = dict(
            correlate(self.event, **self.kw),
            intent="metric",
            input_digest=digest("probe"),
        )
        warm = dict(
            cold,
            request="second",
            provider_requests=["warm"],
            query_ids=["warm-q"],
            started_at=self.end,
        )
        report = matched_cache([(cold, warm)])
        metric = report[("R0010", "metric", "m")]
        self.assertEqual(metric["warm"]["tokens"]["cache_read_input"], 3)
        self.assertIsNone(metric["cold"]["tokens"]["cache_write_input"])
        self.assertEqual(metric["warm"]["cache"]["application"], {"UNKNOWN": 1})
        for bad in (
            dict(warm, principal="other"),
            dict(warm, release="R0009"),
            dict(warm, query_ids=cold["query_ids"]),
        ):
            with self.assertRaises(ValueError):
                matched_cache([(cold, bad)])
