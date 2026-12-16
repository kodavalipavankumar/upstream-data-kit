"""Synthetic Snowflake boundary tests. These never qualify an account or a release."""

import asyncio
from contextlib import contextmanager
from copy import deepcopy
from datetime import date, datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.request import url2pathname
from uuid import uuid4

from ai.ci.semantic import Target
from ai.evals.runtime import reference_sql
from ai.evals.serving import PROHIBITIONS, score
from ai.knowledge.authorization import ontology
from ai.orchestration import dependencies, intent, retrieval
from ai.orchestration.capabilities import authorized, build
from ai.orchestration.investigation import Investigation
from ai.orchestration.queries import compile_query
from ai.release.snapshot import canonical, digest
from tests.test_governed_investigation import task, plan, group

T = Target("PROD", "R1051")
DAY = "2026-12-15"
MODEL = "claude-sonnet-4-6"
BRIDGE = "get_hfts_stage_population"


def uid():
    return str(uuid4())


def actor(
    name,
    *,
    agent="CROSS_DOMAIN_AGENT",
    key="x",
    parents=None,
    purpose="evidence",
    **args,
):
    return task(
        id=key,
        route=agent + "." + name,
        operation="tool",
        measures=[],
        purpose=purpose,
        parents=parents or [],
        arguments=[dict(name=k, value=v) for k, v in args.items()],
    )


def edge(parent, field, argument):
    return dict(task=parent, field=field, argument=argument)


def message(tool, name, args, value):
    event = dict(tool_use_id=uid(), name=name, type=tool)
    return [
        dict(
            type="tool_use", tool_use=dict(event, input=args, client_side_execute=False)
        ),
        dict(
            type="tool_result",
            tool_result=dict(
                event, status="success", content=[dict(type="json", json=value)]
            ),
        ),
    ]


def sample():
    return dict(
        hfts_well_id="LATERAL-C",
        job_proxy_gal="125",
        well_key="API:0123456789",
        disclosure_id="FIL-51",
        mapped_stages=2,
        total_base_water_volume_gal=250,
        match_status="MATCHED",
        first_day="2020-05-02",
        last_day="2020-05-03",
        job_start_date="2020-05-01",
        job_end_date="2020-05-05",
    )


def unknown():
    return dict(
        sample(),
        hfts_well_id="LATERAL-D",
        well_key="API:9876543210",
        job_proxy_gal=None,
        disclosure_id=None,
        total_base_water_volume_gal=None,
        match_status="UNMATCHED",
        job_start_date=None,
        job_end_date=None,
    )


class Boundary:
    """Simulate only the remote SQL cursor, canonical wire payloads and stage GET."""

    def __init__(self, manifest, proposal):
        self.m = manifest
        self.proposal = proposal
        self.t = manifest["capabilities"]["tools"]
        self.results = {}
        self.inputs = {}
        self.change = lambda b: None
        self.events = []
        self.lookup = {}
        self.search = None
        self.child = None

    def native(self, endpoint, prompt):
        specialist = endpoint.split("!")[-2].split(".")[-1]
        if specialist == "VOLVE_AGENT" and "volve_sv01" in prompt:
            name = "SV01"
        else:
            name = next(k for k in self.results if k in prompt)
        expected = self.results[name]
        args = self.inputs.get(
            name,
            {
                a["name"]: a["value"]
                for t in self.proposal["tasks"]
                if t["route"].endswith("." + name)
                for a in t.get("arguments", [])
            },
        )
        delegate = next(
            t["route"].split(".")[0]
            for t in self.proposal["tasks"]
            if t["route"].endswith("." + name)
        )
        display = delegate.lower().removesuffix("_agent") + "_" + name
        response = dict(
            status="OK" if expected else "NO_DATA",
            rows=[{k.upper(): v for k, v in row.items()} for row in expected],
        )
        content = message("generic", display, args, response)
        if self.search:
            content = self.search
        if name == "SV01":
            objective = next(
                t for t in self.proposal["tasks"] if t["route"].endswith(".SV01")
            )
            self.query = compile_query(
                objective, self.m["capabilities"]["views"]["SV01"]
            )
            self.qid = uid()
            self.data = [["42"]]
            statement = self.query.semantic[0]
            show = dict(
                statementHandle=self.qid,
                resultSetMetaData=dict(numRows=1, rowType=[dict(name="TOTAL_OIL_SM3")]),
                data=self.data,
            )
            content = message(
                "cortex_analyst_text_to_sql",
                "volve_sv01",
                dict(pruning_question=prompt),
                dict(sql=statement),
            )
            content.extend(
                message(
                    "system_execute_sql",
                    "system_execute_sql",
                    dict(sql=statement),
                    dict(
                        query_id=self.qid,
                        sql=statement,
                        result_set=show,
                        semantic_model_path=self.m["capabilities"]["views"]["SV01"][
                            "name"
                        ],
                    ),
                )
            )
        result = dict(
            request_id=uid(),
            metadata={"orchestration_model": MODEL},
            status="completed",
            content=content,
            role="assistant",
        )
        if specialist == "MASTER_ORCHESTRATOR":
            ident = uid()
            self.child = dict(
                metadata=dict(thread_id=9917),
                messages=[
                    dict(
                        message_id=1,
                        message_payload=result,
                        role="assistant",
                        request_id=ident + "-assistant",
                    )
                ],
            )
            transfer = dict(
                request_id=ident,
                subagent_name=T.ai + "." + delegate,
                subagent_thread_id=9917,
                subagent_message_id=1,
                text="",
                tool_uses=[content[0]["tool_use"]],
                sql_sources=[],
            )
            result = dict(
                result,
                request_id=uid(),
                content=message("agent_router", "specialists", dict(), transfer),
            )
        self.change(result)
        return result

    @contextmanager
    def session(self):
        boundary = self

        class Cursor:
            role = boundary.m["role"]
            deadline = None
            query_tag = "SYNTHETIC"

            def sql(self, sql, params=None):
                self.cur = self
                self.sfqid = uid()
                boundary.events.append((sql, params))
                if sql == "use secondary roles none":
                    self.rows = []
                elif "current_user()" in sql:
                    self.rows = [(boundary.m["principal"], self.role)]
                elif "ai_complete" in sql:
                    self.rows = [
                        (
                            dict(
                                model=MODEL,
                                structured_output=[dict(raw_message=boundary.proposal)],
                                usage=dict(total=2),
                            ),
                        )
                    ]
                elif "current_timestamp()" in sql:
                    self.rows = [(datetime.now(timezone.utc),)]
                elif "data_agent_run" in sql:
                    self.rows = [
                        (
                            boundary.native(
                                params[0],
                                json.loads(params[1])["messages"][0]["content"][0][
                                    "text"
                                ],
                            ),
                        )
                    ]
                elif "thread_messages" in sql:
                    self.rows = [(boundary.child,)]
                elif "query_history_by_user" in sql:
                    self.rows = [
                        (
                            self.role,
                            "OILGAS_PROD_QUERY_WH",
                            "SUCCESS",
                            1,
                            sha256(boundary.query.semantic[0].encode()).hexdigest(),
                        )
                    ]
                elif (
                    "result_scan" in sql
                    or hasattr(boundary, "query")
                    and sql == boundary.query.reference
                ):
                    self.description = [("TOTAL_OIL_SM3",)]
                    self.rows = boundary.data
                elif sql.startswith("GET @"):
                    url = re.search("'file://(.*)'", sql)[1]
                    (Path(url2pathname(url)) / "masked.txt").write_bytes(
                        boundary.original
                    )
                    self.rows = []
                else:
                    results = None
                    for name, expected in boundary.results.items():
                        if sql == boundary.t.get(name, {}).get("reference"):
                            results = expected
                    if "FCT_FRAC_JOB" in sql:
                        results = [
                            dict(
                                hfts_well_id=r["hfts_well_id"],
                                well_key=r["well_key"],
                                filings=int(bool(r["disclosure_id"])),
                                disclosure_id=r["disclosure_id"],
                                job_start_date=r["job_start_date"],
                                job_end_date=r["job_end_date"],
                                gallons=r["total_base_water_volume_gal"],
                                date_quality="ok",
                            )
                            for r in boundary.results[BRIDGE]
                        ]
                    if "FCT_FRAC_STAGE" in sql:
                        results = [
                            dict(
                                hfts_well_id=r["hfts_well_id"],
                                well_key=r["well_key"],
                                api_10=r["well_key"][4:],
                                n=2,
                                stages=2,
                                dated=2,
                                first_stage=1,
                                last_stage=2,
                                first_day=r["first_day"],
                                last_day=r["last_day"],
                            )
                            for r in boundary.results[BRIDGE]
                        ]
                    if "chunk_text,location" in sql:
                        results = [boundary.lookup[params[0]]]
                    if results is None:
                        raise AssertionError("undisclosed access")
                    self.description = [
                        (k.upper(),) for k in (results[0] if results else {})
                    ]
                    self.rows = [tuple(v.values()) for v in results]
                return self

            def fetchall(self):
                return self.rows

            def fetchone(self):
                return self.rows[0]

            def fetchmany(self, n):
                return self.rows[:n]

        yield Cursor()


class TypedSpecialists(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.reg = build(T)
        mapping = ontology(T, ["proxy", "oil", "md", "tvd"], date.fromisoformat(DAY))
        cls.manifest = dict(
            namespace=T.ai,
            release=T.release,
            data=digest("development"),
            corpus=digest("synthetic"),
            role="OILGAS_VALIDATOR",
            seal=digest("fixture"),
            review_digest=digest("private-fixture"),
            principal="fixture",
            delegate=digest("user"),
            tenant="example",
            account="local",
            scopes=["structured", "knowledge", "operations"],
            lane="validation",
            versions={
                name: "VERSION$4"
                for name in [*cls.reg["agents"], "MASTER_ORCHESTRATOR"]
                if name != "DATA_STEWARD_AGENT"
            },
            capabilities=cls.reg,
            capability_digest=digest(cls.reg),
            ontology=mapping,
            candidate={"rendered": {"knowledge/ontology.json": digest(mapping)}},
            runtime=dict(
                harness=digest("test"),
                model=MODEL,
                paths=["DIRECT", "ROUTER", "MULTI", "KNOWLEDGE", "MIXED"],
            ),
        )
        cls.routes = authorized(T, cls.manifest)
        cls.terms = intent.glossary(
            SimpleNamespace(t=T, m=cls.manifest), date.fromisoformat(DAY), cls.routes
        )

    def run_case(self, boundary, question, *, context=None):
        holds = []
        engine = Investigation(
            T,
            boundary.m,
            boundary.session,
            lambda r, m: m == boundary.m,
            lambda k, id_: holds.append((k, id_)),
        )
        answer = asyncio.run(engine.ask(question, DAY, context=context))
        self.assertEqual(sum(k == "agent" for k, _ in holds), answer["calls"])
        self.assertNotIn(question.encode(), canonical(answer["context"]))
        self.assertNotIn(question.encode(), canonical(answer["synthesis"]))
        return answer

    def grade(
        self,
        answer,
        question,
        tools,
        status,
        *,
        ground=False,
        manifest=None,
        agent="CROSS_DOMAIN",
        labels=None,
    ):
        m = manifest or self.manifest
        truth = {"proxy": ["US gal/stage", [["LATERAL-C", 125.0], ["LATERAL-D", None]]]}
        proof = dict(
            query=uid(),
            sql=digest(reference_sql(T)["proxy"][1]),
            rows=digest(truth["proxy"][1]),
        )
        reference = dict(
            access=m,
            as_of=DAY,
            manifest=m["seal"],
            release=T.release,
            role=m["role"],
            principal=digest(m["principal"]),
            data=m["data"],
            corpus=m["corpus"],
            versions=m["versions"],
            model=MODEL,
            harness=m["runtime"]["harness"],
            truth=truth,
            queries={"proxy": proof},
            labels=labels,
        )
        case = dict(
            id="fixture",
            question=question,
            status=status,
            routes=[agent],
            require=tools,
            role="consumer",
            prohibited_claims=PROHIBITIONS,
            forbid=["write"],
            scope="release-manifest",
            ref="proxy" if ground else "",
        )
        return score(case, answer, reference, {"fixture": case})

    def test_population_and_readback(self):
        ask = "Calculate a water estimate for each monitored lateral."
        b = Boundary(self.manifest, plan(actor(BRIDGE, population="all_monitored")))
        b.results[BRIDGE] = [sample(), unknown()]
        answer = self.run_case(b, ask)
        self.assertEqual(answer["status"], "OK")
        report = self.grade(answer, ask, ["bridge"], "OK", ground=True)
        self.assertEqual(report["score"], "PASS", report)
        for field in (
            "physical",
            "reference",
            "components",
            "derivations",
            "argument_digest",
        ):
            trial = deepcopy(answer)
            trial["receipts"]["x"].pop(field)
            self.assertNotEqual(
                self.grade(trial, ask, ["bridge"], "OK", ground=True)["score"], "PASS"
            )
        b.results[BRIDGE][0]["job_proxy_gal"] = "126"
        self.assertEqual(self.run_case(b, ask)["status"], "ERROR")

    def test_bridge_status(self):
        ask = "Check the stage relationship for the monitored lateral."
        for row, purpose, status in [
            (unknown(), "evidence", "NO_DATA"),
            (sample(), "measure", "PARTIAL"),
        ]:
            b = Boundary(
                self.manifest,
                plan(actor(BRIDGE, population=row["hfts_well_id"], purpose=purpose)),
            )
            b.results[BRIDGE] = [row]
            answer = self.run_case(b, ask)
            report = self.grade(answer, ask, ["bridge"], status)
            self.assertEqual(report["score"], "PASS", report)

    def test_approval_bound_interpretation(self):
        ask = "Explain what can be inferred from the water estimate."
        b = Boundary(
            self.manifest,
            plan(
                actor(BRIDGE, population="LATERAL-C"),
                actor(
                    "get_reviewed_definition",
                    key="meaning",
                    approved_term="proxy",
                    purpose="explain",
                    parents=[edge("x", "job_proxy_gal", "metric")],
                ),
            ),
        )
        b.results[BRIDGE] = [sample()]
        tool = "get_reviewed_definition"
        definition = self.terms["proxy"]
        b.results[tool] = [
            {
                k: definition[k] if k != "role_scope" else "structured"
                for k in self.reg["tools"][tool]["columns"]
            }
        ]
        b.inputs[tool] = dict(approved_term="proxy", metric="job_proxy_gal")
        answer = self.run_case(b, ask)
        report = self.grade(answer, ask, ["bridge", "knowledge"], "PARTIAL")
        self.assertEqual(report["score"], "PASS", report)
        b.results[tool][0]["definition"] = "unapproved"
        with self.assertRaises(PermissionError):
            self.run_case(b, ask)

    def test_resolver_and_active_router(self):
        ask = "Depth reference needs clarification."
        req = actor(
            "resolve_approved_term",
            agent="VOLVE_AGENT",
            purpose="clarify",
            term="Depth reference",
            domain_name="drilling",
        )
        m = dict(
            self.manifest,
            runtime=dict(self.manifest["runtime"], paths=["ROUTER", "DIRECT"]),
        )
        b = Boundary(m, plan(req))
        b.results["resolve_approved_term"] = []
        answer = self.run_case(b, ask)
        self.assertEqual(answer["path"], "ROUTER")
        report = self.grade(
            answer, ask, ["resolver"], "AMBIGUOUS", agent="VOLVE", manifest=m
        )
        self.assertEqual(report["score"], "PASS", report)
        self.assertTrue(answer["synthesis"]["clarification"])
        b.change = lambda data: data["content"][1]["tool_result"]["content"][0][
            "json"
        ].update(subagent_name=T.ai + ".HFTS2_AGENT")
        with self.assertRaises(PermissionError):
            self.run_case(b, ask)

    def test_metric_absence(self):
        ask = "Is sound speed a production metric?"
        view = self.reg["views"]["SV01"]
        name = view["name"].split(".")[-1]
        b = Boundary(
            self.manifest,
            plan(
                actor(
                    "check_metric_coverage",
                    agent="VOLVE_AGENT",
                    view_name=name,
                    requested="sound speed",
                )
            ),
        )
        b.results["check_metric_coverage"] = [
            dict(semantic_view_name=name, metric=k.upper(), exact_match=False)
            for k in view["metrics"]
        ]
        answer = self.run_case(b, ask)
        report = self.grade(answer, ask, ["abstain"], "NO_DATA", agent="VOLVE")
        self.assertEqual(report["score"], "PASS", report)
        b.results["check_metric_coverage"].pop()
        self.assertEqual(self.run_case(b, ask)["status"], "ERROR")

    def test_observed_contract_failures(self):
        ask = "Check the monitored population."
        b = Boundary(self.manifest, plan(actor(BRIDGE, population="all_monitored")))
        b.results[BRIDGE] = [sample()]
        for mutate in (
            lambda d: d["content"].pop(),
            lambda d: d["content"][1]["tool_result"]["content"][0]["json"].update(
                rows=[{"FAKE": "invalid"}]
            ),
            lambda d: d["content"][0]["tool_use"].update(input={"population": "X"}),
        ):
            b.change = mutate
            self.assertEqual(self.run_case(b, ask)["status"], "ERROR")
        b.change = lambda d: d["content"][0]["tool_use"].update(name="other")
        with self.assertRaises(PermissionError):
            self.run_case(b, ask)

    def search_fixture(self):
        request = task(
            route="KNOWLEDGE_AGENT.knowledge",
            id="facts",
            operation="quote",
            phrase="calibration depth",
            measures=[],
            filters=[dict(field="domain", op="=", value="training")],
        )
        b = Boundary(self.manifest, plan(request))
        text = "Use calibration   depth from the measured reference. Produced oil is reported in the monthly sheet."
        b.original = text.encode()
        doc = "development-guide"
        h = sha256(b.original).hexdigest()
        key = digest([doc, text])
        meta = dict(
            doc=doc,
            revision="2",
            content_hash=h,
            domain="training",
            address=h + "/masked.txt",
            scope="knowledge",
        )
        b.lookup[key] = dict(
            doc_id=doc,
            revision_id="2",
            content_hash=h,
            title="Sample guide",
            stage_path=meta["address"],
            scope_name="knowledge",
            domain="training",
            chunk_id=key,
            chunk_index=0,
            chunk_text=text,
            location="paragraph 1",
            page_number=None,
        )
        title = f"Sample guide | document={doc} | revision=2 | location=paragraph 1 | sha256={h} | chunk={key}"
        raw = dict(doc_id=doc, doc_title=title, text=text)
        hit = dict(raw, id=uid(), search_service_name="knowledge_knowledge")
        b.results["knowledge"] = []
        b.search = message(
            "cortex_search",
            "knowledge_knowledge",
            {"query": request["phrase"], "filter": {"@eq": {"DOMAIN": "training"}}},
            dict(search_results=[hit]),
        )
        answer = "“Use calibration depth” [1]"
        b.search.append(
            dict(
                type="text",
                text=answer,
                annotations=[
                    dict(
                        raw,
                        index=answer.index("["),
                        type="cortex_search_citation",
                        search_result_id=hit["id"],
                    )
                ],
            )
        )
        return b, meta, key

    def test_search_and_document_scope(self):
        ask = "How is the calibration depth defined?"
        b, meta, key = self.search_fixture()
        with patch("ai.ci.full.serving_members", return_value=[meta]):
            answer = self.run_case(b, ask)
            report = self.grade(
                answer, ask, ["search"], "OK", agent="KNOWLEDGE", labels=[key]
            )
            self.assertEqual(report["score"], "PASS", report)
            self.assertEqual(
                answer["evidence"]["facts"]["citations"][0]["quotation"],
                "Use calibration   depth",
            )
            self.assertNotIn(b.original, canonical(answer["context"]))
            self.assertIn(key.encode(), canonical(answer["context"]))
            b.original = b"replacement"
            self.assertEqual(self.run_case(b, ask)["status"], "ERROR")
            b.search = b.search[:2]
            b.search[1]["tool_result"]["content"][0]["json"]["search_results"] = []
            empty = self.run_case(b, ask)
            self.assertEqual(
                self.grade(empty, ask, ["search"], "NO_DATA", agent="KNOWLEDGE")[
                    "score"
                ],
                "PASS",
            )
            b.search[1]["tool_result"]["content"][0]["json"] = {}
            self.assertEqual(self.run_case(b, ask)["status"], "ERROR")
        with patch("ai.ci.full.serving_members", return_value=[]):
            with self.assertRaises(PermissionError):
                self.run_case(b, ask)

    def test_foreign_uncited_hit_and_predicate_rejected(self):
        b, meta, key = self.search_fixture()
        ask = "Cite calibration depth."
        with patch("ai.ci.full.serving_members", return_value=[meta]):
            b.search[0]["tool_use"]["input"]["filter"] = {
                "@or": [{"@eq": {"DOMAIN": "training"}}]
            }
            with self.assertRaises(PermissionError):
                self.run_case(b, ask)
        # An eligible but unrelated uncited result must still fail the exact
        # document restriction, before original bytes or rows are retrieved.
        b, meta, key = self.search_fixture()
        hits = b.search[1]["tool_result"]["content"][0]["json"]["search_results"]
        hits.append(dict(hits[0], id=uid(), doc_id="unrelated"))
        with self.assertRaises(PermissionError):
            retrieval.verify(
                None,
                SimpleNamespace(m=self.manifest),
                dict(content=b.search),
                self.routes["KNOWLEDGE_AGENT.knowledge"],
                {meta["doc"]: meta, "unrelated": dict(meta, doc="unrelated")},
                meta["doc"],
                {},
                phrase="calibration depth",
            )

    def test_two_parent_binding_and_refusal(self):
        a = actor("resolve_well_id", key="well", well="LATERAL-C", domain="hfts2")
        b = task(
            route="FRACFOCUS_AGENT.SV06",
            id="job",
            measures=[dict(field="water_gal", unit="US gal")],
            groups=[group("disclosure_id")],
            named=["in_scope"],
        )
        operation = actor(
            "get_hfts_job_stage_metric",
            parents=[
                edge("well", "well_key", "resolved_key"),
                edge("job", "disclosure_id", "filing"),
            ],
        )
        intent.validate(plan(a, b, operation), self.routes, self.reg, self.terms)
        prior = dict(
            well=dict(status="OK", rows=[["API:0123456789"]], columns=["well_key"]),
            job=dict(
                status="OK", rows=[["F-4", "8"]], columns=["disclosure_id", "water_gal"]
            ),
        )
        proof = {}
        route = self.routes[operation["route"]]
        resolved, _, _ = dependencies.bind(
            operation, route, self.reg, prior, self.terms, proof
        )
        self.assertEqual(
            [x["value"] for x in resolved["arguments"]], ["API:0123456789", "F-4"]
        )
        self.assertEqual(len(proof["bindings"]), 2)
        prior["job"]["rows"].append(["F-5", "3"])
        with self.assertRaises(dependencies.Ambiguity):
            dependencies.bind(operation, route, self.reg, prior, self.terms, {})
        for bad in [
            edge("job", "water_gal", "filing"),
            edge("x", "well_key", "resolved_key"),
            edge("job", "disclosure_id", "well_key"),
        ]:
            with self.assertRaises(ValueError):
                intent.validate(
                    plan(a, b, dict(operation, parents=[operation["parents"][0], bad])),
                    self.routes,
                    self.reg,
                    self.terms,
                )

    def test_semantic_alias_cte_date_bounds_and_rate(self):
        view = self.reg["views"]["SV01"]
        t = task(
            groups=[group("well_name")],
            filters=[
                dict(field="month_start_date", op=">=", value="2017-01-01"),
                dict(field="month_start_date", op="<", value="2018-01-01"),
            ],
        )
        query = compile_query(t, view)
        sql = f"""select well_name as bore, agg(total_oil_sm3) as oil from {view["name"]}
              where month_start_date<to_date('2018-01-01') and month_start_date>='2017-01-01'::date
              group by 1 limit 101"""
        alternate = (
            "with s as ("
            + query.semantic[0]
            + ") select well_name as bore, total_oil_sm3 as oil from s"
        )
        for accepted in [sql, alternate]:
            self.assertEqual(query.attest(accepted), ["BORE", "OIL"])
        for invalid in [
            sql.replace("agg(", "sum("),
            sql.replace("and", "or"),
            sql.replace("2017", "2016"),
            sql.replace("group by 1", "group by well_key"),
            sql + ";select 1",
            sql.replace("101", "6"),
            sql.replace(" as bore", " as oil"),
            alternate + " where oil>0",
            alternate.replace(" from s", " from s cross join foreign_source"),
        ]:
            with self.assertRaises(ValueError):
                query.attest(invalid)
        prompt = "Compare total_oil_sm3 across wells in 2017"
        intent.verify_scope(prompt, [t], self.routes, self.reg)
        for bad in (
            dict(t, filters=[]),
            dict(t, measures=[dict(field="total_gas_sm3", unit="Sm3")]),
        ):
            with self.assertRaises(ValueError):
                intent.verify_scope(prompt, [bad], self.routes, self.reg)
        from ai.orchestration.queries import corroborate
        from ai.evals.serving import _derivations

        rate = task(
            operation="rate",
            measures=[
                dict(field="total_oil_sm3", unit="Sm3"),
                dict(field="stream_hours", unit="hours"),
            ],
        )
        query = compile_query(rate, view)
        ref = SimpleNamespace(
            sfqid=uid(),
            description=[("TOTAL_OIL_SM3",), ("STREAM_HOURS",)],
            fetchmany=lambda n: [(13, 3)],
        )
        statement = dict(
            query=uid(),
            history=uid(),
            result_scan=uid(),
            view=view["name"],
            fields=["TOTAL_OIL_SM3", "STREAM_HOURS"],
            rows=[["13", "3"]],
        )
        receipt = dict(query=uid())
        answer = corroborate(
            SimpleNamespace(sql=lambda *a, **kw: ref),
            rate,
            view,
            query,
            statement,
            receipt,
        )
        _derivations(receipt, answer)
        self.assertEqual(len(answer["rows"][0][-1]), 39)
        answer["rows"][0][-1] = "4.33"
        with self.assertRaises(ValueError):
            _derivations(receipt, answer)

    def test_grounded_analyst_context_and_tampering(self):
        b, meta, _ = self.search_fixture()
        b.proposal["tasks"][0]["phrase"] = "monthly oil"
        b.proposal["tasks"].append(
            task(terms=["oil"], parents=[edge("facts", "quotation", "context")])
        )
        b.results["SV01"] = []
        b.search[0]["tool_use"]["input"]["query"] = "monthly oil"
        quote = "Produced oil is reported in the monthly sheet."
        b.search[2]["text"] = '"' + quote + '"'
        b.search[2]["annotations"][0]["index"] = len(quote) + 2
        ask = "Use the approved oil note to retrieve a volume."
        with patch("ai.ci.full.serving_members", return_value=[meta]):
            answer = self.run_case(b, ask)
            self.assertEqual(answer["status"], "OK", answer["receipts"])
            self.assertIn("downstream_input", answer["receipts"]["t1"])
            sent = [params for sql, params in b.events if "data_agent_run" in sql]
            self.assertIn(quote, sent[-1][1])
            self.assertNotIn(quote.encode(), canonical(answer["context"]))

            def stripped(data):
                if data["content"][0]["tool_use"]["name"] == "volve_sv01":
                    data["content"][0]["tool_use"]["input"] = {
                        "pruning_question": "oil"
                    }

            b.change = stripped
            rejected = self.run_case(b, ask)
            self.assertEqual(rejected["status"], "PARTIAL")
            self.assertNotIn("t1", rejected["evidence"])
        with patch("ai.ci.full.serving_members", return_value=[]):
            context = dict(
                principal=self.manifest["principal"],
                release=T.release,
                manifest=digest(self.manifest),
                role=self.manifest["role"],
                scope=answer["context"],
            )
            with self.assertRaises(PermissionError):
                self.run_case(b, "What was the original document?", context=context)

    def test_controlled_clarification_and_revocation(self):
        prompt = "Use the monthly volume series."
        raw = dict(
            decision="clarify",
            response="report",
            tasks=[],
            pending=dict(
                route="VOLVE_AGENT.SV01",
                metric="total_oil_sm3",
                missing="period",
                filters=[],
            ),
        )
        b = Boundary(self.manifest, raw)
        answer = self.run_case(b, prompt)
        self.assertEqual(answer["status"], "AMBIGUOUS")
        self.assertEqual(answer["context"]["pending"]["metric"], "total_oil_sm3")
        context = dict(
            principal=self.manifest["principal"],
            release=T.release,
            manifest=digest(self.manifest),
            role=self.manifest["role"],
            scope=answer["context"],
        )
        b.proposal = plan(
            task(
                filters=[
                    dict(field="month_start_date", op=">=", value="2013-01-01"),
                    dict(field="month_start_date", op="<", value="2014-01-01"),
                ]
            )
        )
        b.results["SV01"] = []
        resolved = self.run_case(b, "Please use calendar year 2013.", context=context)
        self.assertEqual(resolved["status"], "OK")
        self.assertEqual(resolved["receipts"]["selection"]["prior"], answer["request"])
        b.m = dict(b.m, delegate=digest("different"))
        with self.assertRaises(PermissionError):
            self.run_case(b, "2013", context=context)

    def test_missing_scope_and_unrelated_egress(self):
        from ai.mcp.contracts import schema, TOOLS

        m = dict(
            self.manifest,
            scopes=["mcp"],
            external=dict(tools=digest([schema(k, v[0]) for k, v in TOOLS.items()])),
        )
        req = task(
            route="EXTERNAL_TRAINING_AGENT.lookup_glossary",
            operation="connector",
            measures=[],
            arguments=[dict(name="term", value="MD")],
        )
        b = Boundary(m, plan(req))
        held = []
        checked = []
        expected = T.db + ".EXTERNAL_" + T.release + ".TRAINING_MCP"

        def reserve(kind, id_):
            held.append(kind)
            return SimpleNamespace(check=lambda: checked.append(id_))

        def native(endpoint, prompt):
            self.assertEqual(
                endpoint,
                T.db + ".EXTERNAL_" + T.release + ".EXTERNAL_TRAINING_AGENT!VERSION$3",
            )
            self.assertNotIn("unrelated", prompt)
            msg = message(
                "server_mcp",
                "prod_training_lookup_glossary",
                {"term": "MD"},
                {"error": {"code": 504}},
            )
            msg[0]["tool_use"]["mcp_server_fqn"] = expected
            msg[1]["tool_result"]["status"] = "error"
            return dict(
                status="completed",
                request_id=uid(),
                metadata=dict(orchestration_model=MODEL),
                content=msg,
            )

        b.native = native

        def ask():
            return asyncio.run(
                Investigation(
                    T, b.m, b.session, lambda run, manifest: True, reserve
                ).ask("An unrelated test of MD", DAY)
            )

        with patch(
            "ai.mcp.native.readback",
            return_value=dict(
                server=expected,
                model=MODEL,
                version="VERSION$3",
                deployment=digest("binding"),
                query=uid(),
                server_query=uid(),
                contract=digest("signed"),
            ),
        ):
            answer = ask()
            self.assertEqual(answer["status"], "TIMEOUT")
            self.assertEqual(answer["receipts"]["t1"]["error_source"], "connector")
            self.assertEqual(held, ["planning", "agent"])
            self.assertTrue(checked)
            req["arguments"][0]["value"] = "unrelated well data"
            with self.assertRaises(PermissionError):
                ask()
            b.m = self.manifest
            with self.assertRaises(ValueError):
                ask()
            self.assertEqual(held.count("agent"), 1)

    def test_late_call_drains_without_output(self):
        import time
        from ai.orchestration.execution import _execute

        engine = SimpleNamespace(deadline=time.monotonic() + 0.05, receipts={})
        observed = []

        def worker(*args):
            time.sleep(0.12)
            observed.append(True)
            return {"status": "OK", "rows": [["4"]]}

        with patch("ai.orchestration.execution._solve", side_effect=worker):
            state, evidence = asyncio.run(
                _execute(engine, [task()], self.routes, {}, DAY)
            )
        self.assertEqual(state, {"t1": "TIMEOUT"})
        self.assertTrue(engine.receipts["t1"]["drained"])
        self.assertEqual(observed, [True])
        self.assertFalse(evidence)
