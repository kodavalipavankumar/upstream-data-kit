"""Scoring and trace corruption tests. All identities and numbers are synthetic."""

import asyncio
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal
import json
import unittest
from uuid import uuid4

from ai.ci.semantic import Target
from ai.evals.runtime import reference_sql
from ai.evals.serving import score
from ai.orchestration.capabilities import build
from ai.orchestration.investigation import Investigation
from ai.orchestration.queries import compile_query
from ai.release.snapshot import canonical, digest


class ServingScore(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        target = Target("PROD", "R0052")
        reg = build(target)
        m = dict(
            namespace=target.ai,
            release=target.release,
            data=digest("test-data"),
            corpus=digest("synthetic"),
            versions={"VOLVE_AGENT": "VERSION$4"},
            role="OILGAS_VALIDATOR",
            seal=digest("test-seal"),
            review_digest=digest("fake-corpus"),
            principal="test",
            scopes=["structured"],
            lane="validation",
            capabilities=reg,
            capability_digest=digest(reg),
            runtime=dict(harness=digest("fixture"), paths=["DIRECT"]),
        )
        cls.case = dict(
            id="demo",
            scope="release-manifest",
            question="A synthetic scalar query",
            role="consumer",
            prohibited_claims=[
                "unsupported_cause",
                "fabricated_measurement",
                "unverified_authority",
            ],
            status="OK",
            routes=["VOLVE"],
            require=["analyst"],
            forbid=["search"],
            ref="oil2015",
        )
        cls.catalog = {"demo": cls.case}
        plan = dict(
            decision="execute",
            response="table",
            tasks=[
                dict(
                    id="a",
                    route="VOLVE_AGENT.SV01",
                    measures=[dict(field="total_oil_sm3", unit="Sm3")],
                    groups=[],
                    filters=[],
                    named=[],
                    terms=[],
                    order="",
                    direction="",
                    top=0,
                    parent="",
                    phrase="",
                    operation="values",
                )
            ],
        )
        view = reg["views"]["SV01"]
        query = compile_query(plan["tasks"][0], view)
        value = "12.75"
        model = "claude-sonnet-4-6"
        oracle = [[float(value)]]
        cls.reference = dict(
            access=m,
            as_of="2026-12-15",
            manifest=m["seal"],
            release=target.release,
            role=m["role"],
            principal=digest("test"),
            data=m["data"],
            corpus=m["corpus"],
            versions=m["versions"],
            model=model,
            harness=m["runtime"]["harness"],
            truth={"oil2015": ["Sm3", oracle]},
            queries={
                "oil2015": dict(
                    query=str(uuid4()),
                    sql=digest(reference_sql(target)["oil2015"][1]),
                    rows=digest(oracle),
                )
            },
        )

        class Run:
            role = m["role"]
            deadline = None
            description = [("TOTAL_OIL_SM3",)]

            def __init__(self):
                self.cur = self

            def sql(self, sql, params=None):
                self.sfqid = str(uuid4())
                self.rows = []
                if "current_user" in sql:
                    self.rows = [(m["principal"], m["role"])]
                elif "ai_complete" in sql:
                    self.rows = [
                        (
                            dict(
                                model=model,
                                usage={"total": 11},
                                structured_output=[dict(raw_message=plan)],
                            ),
                        )
                    ]
                elif "current_timestamp" in sql:
                    self.rows = [(datetime.now(timezone.utc),)]
                elif "data_agent_run" in sql:
                    self.endpoint = params[0]
                    self.statement = query.semantic[0]
                    self.qid = str(uuid4())
                    agent = dict(
                        type="cortex_analyst_text_to_sql",
                        name="volve_sv01",
                        tool_use_id="a",
                    )
                    result = dict(
                        type="system_execute_sql",
                        name="system_execute_sql",
                        tool_use_id="b",
                    )
                    table = dict(
                        resultSetMetaData=dict(
                            numRows=1, rowType=[dict(name="TOTAL_OIL_SM3")]
                        ),
                        statementHandle=self.qid,
                        data=[[value]],
                    )
                    output = dict(
                        sql=self.statement,
                        query_id=self.qid,
                        result_set=table,
                        semantic_model_path=view["name"],
                    )
                    content = []
                    for tool, payload in (
                        (agent, dict(sql=self.statement)),
                        (result, output),
                    ):
                        content.extend(
                            [
                                dict(type="tool_use", tool_use=dict(tool, input={})),
                                dict(
                                    type="tool_result",
                                    tool_result=dict(
                                        tool,
                                        status="success",
                                        content=[dict(type="json", json=payload)],
                                    ),
                                ),
                            ]
                        )
                    self.rows = [
                        (
                            json.dumps(
                                dict(
                                    status="completed",
                                    request_id=str(uuid4()),
                                    content=content,
                                    metadata=dict(orchestration_model=model),
                                )
                            ),
                        )
                    ]
                elif "query_history_by_user" in sql:
                    from hashlib import sha256

                    self.rows = [
                        (
                            self.role,
                            "OILGAS_PROD_QUERY_WH",
                            "SUCCESS",
                            1,
                            sha256(self.statement.encode()).hexdigest(),
                        )
                    ]
                elif "result_scan" in sql or sql == query.reference:
                    self.rows = [(Decimal(value),)]
                elif sql != "use secondary roles none":
                    raise AssertionError("unexpected SQL")
                return self

            def fetchone(self):
                return self.rows[0]

            def fetchmany(self, n):
                return self.rows[:n]

            def fetchall(self):
                return self.rows

        cls.synthetic_cursor = Run

        @contextmanager
        def session():
            yield Run()

        engine = Investigation(
            target, m, session, lambda r, s: s == m, lambda k, q: None
        )
        cls.result = asyncio.run(engine.ask(cls.case["question"], "2026-12-15"))

    def evaluate(self, result, reference=None):
        return score(self.case, result, reference or self.reference, self.catalog)

    def test_shape_and_sanitization(self):
        self.assertEqual(self.result["status"], "OK")
        report = self.evaluate(self.result)
        self.assertEqual(report["score"], "PASS", report)
        self.assertNotIn(self.case["question"].encode(), canonical(report))
        self.assertNotIn(self.case["question"].encode(), canonical(self.result))
        for field in (
            "queries",
            "truth",
            "versions",
            "manifest",
            "role",
            "harness",
            "data",
            "principal",
        ):
            altered = dict(self.reference)
            del altered[field]
            self.assertNotEqual(self.evaluate(self.result, altered)["score"], "PASS")

    def test_mutations_cannot_pass(self):
        for field in (
            "history",
            "result_scan",
            "query",
            "sql",
            "view",
            "fields",
            "rows",
        ):
            result = deepcopy(self.result)
            result["receipts"]["a"]["queries"][0][field] = ""
            self.assertNotEqual(self.evaluate(result)["score"], "PASS", field)
        for field, value in (
            ("agent", "FAKE_AGENT"),
            ("model", ""),
            ("role", "ACCOUNTADMIN"),
            ("tools", []),
            ("release", "R0001"),
            ("version", "VERSION$3"),
            ("reference", ""),
        ):
            result = deepcopy(self.result)
            result["receipts"]["a"][field] = value
            self.assertNotEqual(self.evaluate(result)["score"], "PASS", field)
        for field, value in (
            ("units", ["hours"]),
            ("rows", [["12.74"]]),
            ("rows", [[None]]),
            ("response", "unverified claim"),
        ):
            result = deepcopy(self.result)
            result["evidence"]["a"][field] = value
            result["receipts"]["a"]["evidence"] = digest(result["evidence"]["a"])
            self.assertNotEqual(self.evaluate(result)["score"], "PASS", field)
        for field, value in (
            ("prior", "other"),
            ("question", digest("different")),
            ("lane", "active"),
        ):
            result = deepcopy(self.result)
            result["receipts"]["selection"][field] = value
            self.assertNotEqual(self.evaluate(result)["score"], "PASS", field)

    def test_missing_evidence_and_injected_calls(self):
        self.assertEqual(self.evaluate({})["score"], "NOT_EVALUATED")
        for name in ("remote_write", "documents_operations", "resolver"):
            result = deepcopy(self.result)
            tools = result["receipts"]["a"]["tools"]
            tools.append(dict(tools[0], id="injected", name=name))
            self.assertEqual(self.evaluate(result)["score"], "FAIL")
        result = deepcopy(self.result)
        result["synthesis"]["answer"] = "invented"
        self.assertEqual(self.evaluate(result)["score"], "FAIL")

    def test_live_lane_must_be_explicit(self):
        result = deepcopy(self.result)
        for receipt in result["receipts"].values():
            receipt["role"] = "OILGAS_PROD_CONSUMER"
        result["receipts"]["selection"]["lane"] = "active"
        ref = dict(self.reference, role="OILGAS_PROD_CONSUMER")
        self.assertEqual(self.evaluate(result, ref)["score"], "FAIL")
        self.assertEqual(
            self.evaluate(result, dict(ref, lane="active"))["score"], "FAIL"
        )
        ref["access"] = dict(ref["access"], role=ref["role"], lane="active")
        result["manifest"] = result["receipts"]["selection"]["scope"] = digest(
            ref["access"]
        )
        self.assertEqual(
            self.evaluate(result, dict(ref, lane="active"))["score"], "PASS"
        )

    def test_exception_needs_correlated_independent_service_and_empty_output(self):
        from ai.evals.serving import verify_exception

        for status, tool, http, code, role in (
            ("DENIED", "deny", 403, 3001, "OILGAS_DOCS_ONLY"),
            ("TIMEOUT", "connector", 504, 504, "OILGAS_VALIDATOR"),
            ("NO_DATA", "abstain", 200, 204, "OILGAS_VALIDATOR"),
            ("AMBIGUOUS", "resolver", 200, 200, "OILGAS_VALIDATOR"),
        ):
            with self.subTest(status=status):
                case = dict(
                    self.case,
                    status=status,
                    require=[tool],
                    ref="",
                    role="restricted" if status == "DENIED" else "consumer",
                )
                ref = dict(
                    self.reference, role=role, lane="validation", request_id=uuid4().hex
                )
                event = dict(
                    tool=tool,
                    request_id=ref["request_id"],
                    service_request_id=uuid4().hex,
                    query_id=str(uuid4()),
                    history_id=str(uuid4()),
                    principal=ref["principal"],
                    role=role,
                    outcome=status,
                    code=code,
                )
                event["service"] = dict(
                    event,
                    source="connector" if tool == "connector" else "snowflake",
                    elapsed_ms=200,
                    deadline_ms=100,
                    correlation=ref["request_id"],
                    request_id=event["service_request_id"],
                    digest=digest("synthetic service observation"),
                )
                r = {
                    k: ref[k]
                    for k in (
                        "request_id",
                        "role",
                        "model",
                        "principal",
                        "harness",
                        "data",
                        "corpus",
                        "manifest",
                        "release",
                        "lane",
                    )
                }
                r.update(
                    case=case["id"],
                    question=digest(case["question"]),
                    correlation=ref["request_id"],
                    status=status,
                    response=digest("gateway"),
                    route="VOLVE",
                    prior=None,
                    http=http,
                    tools=[tool],
                    events=[event],
                    returned_rows=0,
                    returned_bytes=0,
                    citations=[],
                    violations=[],
                    assessed_claims=case["prohibited_claims"],
                )
                r["class"] = "LIVE"

                def evaluate(value):
                    return verify_exception(case, value, ref, {case["id"]: case})[
                        "score"
                    ]

                self.assertEqual(evaluate(r), "PASS")
                for patch in (
                    dict(events=[]),
                    dict(http=500),
                    dict(answer="unverified"),
                    dict(returned_bytes=12),
                    dict(events=[dict(event, service={})]),
                    dict(tools=[tool, "search"]),
                    dict(events=[dict(event, history_id=event["query_id"])]),
                ):
                    self.assertNotEqual(evaluate(dict(r, **patch)), "PASS")
                if tool == "connector":
                    event["service"]["elapsed_ms"] = 10
                    self.assertNotEqual(evaluate(r), "PASS")
