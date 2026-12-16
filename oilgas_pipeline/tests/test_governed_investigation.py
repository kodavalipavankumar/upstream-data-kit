"""Contract tests with synthetic records. No Snowflake acceptance evidence."""

import asyncio
from contextlib import contextmanager
from copy import deepcopy
from datetime import date
from decimal import Decimal
import unittest
from unittest.mock import patch

import yaml

from ai.ci.semantic import ROOT, Target, views
from ai.orchestration.capabilities import build, describe, authorized
from ai.orchestration.execution import _trace, _link, _summary, _execute
from ai.orchestration.intent import validate, directory, schema
from ai.orchestration.investigation import Investigation
from ai.orchestration.queries import compile_query, compare
from ai.orchestration.retrieval import _excerpt
from ai.release.snapshot import canonical, digest

T = Target("DEV", "R0017")


def task(**kwargs):
    return dict(
        dict(
            id="t1",
            route="VOLVE_AGENT.SV01",
            operation="values",
            measures=[dict(field="total_oil_sm3", unit="Sm3")],
            groups=[],
            named=[],
            filters=[],
            order="",
            direction="",
            top=0,
            parent="",
            terms=[],
            phrase="",
        ),
        **kwargs,
    )


def group(field="wellbore_norm", grain="raw", width=""):
    return dict(field=field, grain=grain, width=width)


def plan(*tasks, response="report"):
    return dict(decision="execute", response=response, tasks=list(tasks))


class Governed(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.reg = build(T)
        cls.m = dict(
            namespace=T.ai,
            release=T.release,
            data=digest("sample"),
            corpus=digest("docs"),
            capabilities=cls.reg,
            capability_digest=digest(cls.reg),
            role="OILGAS_DEV_VALIDATOR",
            scopes=["structured", "operations", "knowledge"],
            principal="fixture",
            versions={name: "VERSION$3" for name in cls.reg["agents"]},
        )
        cls.routes = authorized(T, cls.m)

    def resolve(self, *tasks, response="report"):
        return validate(plan(*tasks, response=response), self.routes, self.reg, {})

    def query(self, item):
        self.resolve(item)
        return compile_query(
            item, self.reg["views"][self.routes[item["route"]]["resource"]]
        )

    def test_all_assets_and_scope(self):
        self.assertEqual(len(self.reg["views"]), 18)
        for k, v in self.reg["views"].items():
            self.assertTrue(v["verified"])
            self.assertTrue(v["metrics"])
            self.assertEqual(set(v["metrics"]), set(views(T)[k]["metrics"]))
            self.assertTrue(all(m["unit"] for m in v["metrics"].values()))
        self.assertIn("CROSS_DOMAIN_AGENT.SV12", self.routes)
        routes = authorized(T, dict(self.m, scopes=["knowledge"]))
        self.assertTrue(routes)
        self.assertFalse(any(".SV" in k for k in routes))
        self.assertFalse("total_oil_sm3" in str(directory(self.reg, routes, {})))
        for changes in (
            dict(scopes=[]),
            dict(capability_digest=""),
            dict(versions={"VOLVE_AGENT": "DEFAULT"}),
        ):
            with self.assertRaises(PermissionError):
                authorized(T, dict(self.m, **changes))
        self.assertNotIn(
            "sql", schema(self.routes)["properties"]["tasks"]["items"]["properties"]
        )

    def test_new_capability_without_code_changes(self):
        source = views(T)["SV01"]
        policy = yaml.safe_load((ROOT / "ai/orchestration/semantics.yaml").read_text())[
            "views"
        ]["SV01"]
        source["ddl"] = (
            source["ddl"]
            .replace(
                "DIMENSIONS (",
                "DIMENSIONS (f.zone AS f.zone WITH SYNONYMS ('block, district'),",
            )
            .replace(
                "METRICS (",
                "METRICS (f.max_oil AS max(f.oil_sm3) WITH SYNONYMS ('peak volume'),",
            )
        )
        with self.assertRaises(ValueError):
            describe(source, policy)
        policy["measures"]["max_oil"] = "Sm3"
        reg = deepcopy(self.reg)
        reg["views"]["SV01"] = describe(source, policy)
        reg["agents"]["NEW_AGENT"] = reg["agents"]["VOLVE_AGENT"]
        routes = authorized(
            T,
            dict(
                self.m,
                versions={"NEW_AGENT": "VERSION$42"},
                capabilities=reg,
                capability_digest=digest(reg),
            ),
        )
        item = task(
            route="NEW_AGENT.SV01",
            groups=[group("zone")],
            measures=[dict(field="max_oil", unit="Sm3")],
        )
        self.assertEqual(validate(plan(item), routes, reg, {}), [item])
        self.assertIn("block, district", str(directory(reg, routes, {})))
        for bad in (
            source["ddl"].replace("PRIMARY KEY (well_key)", "PRIMARY KEY (unsafe)"),
            source["ddl"].replace("max(f.oil_sm3)", "max(f.oil_sm3);delete"),
            source["ddl"] + " -- unsafe",
        ):
            with self.assertRaises(ValueError):
                describe(dict(source, ddl=bad), policy)

    def test_dates_units_filters(self):
        def period(op, v):
            return dict(field="month_start_date", op=op, value=v)

        for year in (1600, 2000, 2024, 2400):
            self.resolve(
                task(
                    filters=[
                        period(">=", f"{year}-02-29"),
                        period("<", f"{year}-03-03"),
                    ]
                )
            )
        for args in (
            dict(filters=[period(">=", "2100-02-29")]),
            dict(filters=[period(">", "2024-04-01"), period("<=", "2024-04-01")]),
            dict(filters=[period(">", "2025-02-28"), period("<", "2024-12-01")]),
            dict(filters=[period("is null", "junk")]),
            dict(filters=[period(";", "2024-01-01")]),
            dict(filters=[dict(field="rogue", op="=", value="x")]),
            dict(groups=[group("month_start_date", "day")]),
            dict(measures=[dict(field="total_oil_sm3", unit="barrel")]),
            dict(groups=[group("well_key", "bin", "1")]),
            dict(top=1),
            dict(sql="select 1"),
            dict(terms=["fabricated"]),
            dict(route="DOCUMENTS_AGENT.completions"),
        ):
            with (
                self.subTest(args=args),
                self.assertRaises((PermissionError, ValueError)),
            ):
                self.resolve(task(**args))

    def test_multimetric_order_rate_and_native_sql(self):
        item = task(
            measures=[
                dict(field="total_oil_sm3", unit="Sm3"),
                dict(field="stream_hours", unit="hours"),
            ],
            groups=[group("well_name")],
            operation="rate",
            order="total_oil_sm3",
            direction="desc",
            top=4,
            filters=[dict(field="well_name", op="=", value="O'Brian")],
        )
        q = self.query(item)
        self.assertIn("left join " + T.schema("MART") + ".DIM_WELL", q.reference)
        self.assertNotIn("Brian", q.reference)
        self.assertEqual(q.params, ("O'Brian",))
        self.assertIn(
            "group by 1 order by total_oil_sm3 desc nulls last, well_name asc nulls last limit 4",
            q.reference,
        )
        for sql in q.semantic:
            q.attest(sql.replace("select", "SELECT") + ";")
            for bad in (
                sql.replace("Brian", "Brian2"),
                sql.replace("limit 4", "limit 5"),
                sql.replace("desc", "asc"),
                sql.replace(T.ai, T.schema("MART")),
                sql + " UNION SELECT 1",
                sql + "; select 1",
                sql + " --",
                sql.replace("w.well_name", "f.well_name"),
            ):
                with self.assertRaises(ValueError):
                    q.attest(bad)
        data = [["x", "7.125", "2"], ["y", None, "1"]]
        rows = [("x", Decimal("7.125"), 2), ("y", None, 1)]
        compare(q, data, rows, True)
        compare(q, data[::-1], rows, False)
        for invalid in (
            data[::-1],
            data[:1],
            [data[0], data[0]],
            [["x", "7.1250", "2.00001"], data[1]],
            [data[0], ["y", "0", "1"]],
            [["x", "NaN", "2"], data[1]],
        ):
            with self.assertRaises(ValueError):
                compare(q, invalid, rows, True)

    def test_bin_and_trend(self):
        item = task(
            route="HFTS2_AGENT.SV10",
            measures=[dict(field="mean_brittleness_pct", unit="percent")],
            groups=[group("depth_md_ft", "bin", "250")],
        )
        self.assertIn("floor(f.depth_md_ft/250)*250", self.query(item).reference)
        for bad in ("0", "-10", "ft"):
            with self.assertRaises(ValueError):
                self.resolve(dict(item, groups=[group("depth_md_ft", "bin", bad)]))
        item = task(
            operation="trend",
            groups=[group("month_start_date", "quarter")],
            order="month_start_date",
            direction="asc",
        )
        self.resolve(item, response="line")
        self.assertIn(
            "date_trunc('quarter',f.month_start_date)", self.query(item).reference
        )
        with self.assertRaises(ValueError):
            self.resolve(dict(item, order="", direction=""))

    def test_document_dependencies(self):
        first = task(
            route="VOLVE_AGENT.SV04",
            groups=[group("pdf_doc_id")],
            measures=[dict(field="reports", unit="reports")],
        )
        second = task(
            id="t2",
            route="DOCUMENTS_AGENT.operations",
            parent="t1",
            measures=[],
            phrase="drilling",
            operation="quote",
        )
        third = dict(first, id="t3", parent="t2")
        self.resolve(first, second, third)
        routes = [self.routes[t["route"]] for t in [first, second, third]]
        parent = dict(status="OK", columns=["pdf_doc_id", "reports"], rows=[["A", "1"]])
        self.assertEqual(_link(second, routes[1], self.reg, routes[0], parent)[1], "A")
        modified, _ = _link(
            third,
            routes[2],
            self.reg,
            routes[1],
            dict(status="OK", citations=[dict(document="A")]),
        )
        self.assertEqual(modified["filters"][0]["value"], "A")
        for pair in (
            (first, dict(first, id="t2")),
            (first, dict(second, parent="t2")),
            (task(), second),
            (dict(first, parent="t2"), second),
            (task(), dict(third, parent="t1")),
        ):
            with self.assertRaises(ValueError):
                self.resolve(*pair)
        self.assertEqual(
            _excerpt(dict(text='"B" [1]'), dict(index=4, text="A B C")), "B"
        )
        with self.assertRaises(ValueError):
            _excerpt(dict(text='"B" [1]'), dict(index=4, text="A C"))

    def test_typed_trace(self):
        item = task()
        q = self.query(item)
        route = self.routes[item["route"]]
        tool = dict(
            name="volve_sv01", type="cortex_analyst_text_to_sql", tool_use_id="u"
        )
        result = dict(
            tool,
            status="success",
            content=[dict(type="json", json=dict(sql=q.semantic[0]))],
        )
        content = [
            dict(type="tool_use", tool_use=dict(tool, input={})),
            dict(type="tool_result", tool_result=result),
        ]
        _trace(dict(content=content), route, q, None, {})
        with self.assertRaises(ValueError):
            _trace(dict(content=content[:1]), route, q, None, {})
        with self.assertRaises(ValueError):
            _trace(dict(content=content), route, q, dict(bindings=[{}]), {})
        result["content"][0]["json"]["sql"] = "select 1"
        with self.assertRaises(ValueError):
            _trace(dict(content=content), route, q, None, {})
        content[0]["tool_use"]["name"] = "foreign"
        with self.assertRaises(PermissionError):
            _trace(dict(content=content), route, q, None, {})

    def test_no_private_question_or_prompt(self):
        m = self.m

        class Run:
            role = m["role"]
            deadline = None

            def sql(self, sql, params=None):
                self.cur = self
                self.sfqid = "planning"
                self.statement = sql
                return self

            def fetchone(self):
                if "ai_complete" in self.statement:
                    return (
                        dict(
                            model="claude-sonnet-4-6",
                            usage={"total": 3},
                            structured_output=[
                                dict(
                                    raw_message=dict(
                                        decision="clarify", tasks=[], response="report"
                                    )
                                )
                            ],
                        ),
                    )
                return (m["principal"], m["role"])

        @contextmanager
        def session():
            yield Run()

        holds = []
        engine = Investigation(
            T, m, session, lambda r, s: s == m, lambda k, id: holds.append(k)
        )
        question = "How does our unusual new definition compare?"
        result = asyncio.run(engine.ask(question, date.today().isoformat()))
        self.assertNotIn(question.encode(), canonical(result))
        self.assertEqual(
            (result["status"], result["calls"], holds), ("AMBIGUOUS", 0, ["planning"])
        )
        self.assertEqual(result["manifest"], digest(m))
        with self.assertRaises(PermissionError):
            asyncio.run(engine.ask(question, "2025-01-01"))

    def test_independent_failure_isolation(self):
        import time

        class Engine:
            deadline = time.monotonic() + 5
            receipts = {}

        first = task()
        other = task(
            id="t2",
            route="VOLVE_AGENT.SV04",
            measures=[dict(field="reports", unit="reports")],
            groups=[group("pdf_doc_id")],
        )
        dependent = task(
            id="t3",
            parent="t2",
            route="DOCUMENTS_AGENT.operations",
            measures=[],
            operation="quote",
            phrase="drilling",
        )
        items = self.resolve(first, other, dependent)

        def one_failure(engine, item, *args):
            if item["id"] == "t2":
                raise ValueError("missing")
            return dict(status="OK", rows=[["3"]])

        with patch(
            "ai.orchestration.execution._solve",
            side_effect=one_failure,
        ):
            states, evidence = asyncio.run(
                _execute(Engine(), items, self.routes, {}, "2026-12-15")
            )
        self.assertEqual(states, {"t1": "OK", "t2": "ERROR", "t3": "BLOCKED"})
        self.assertEqual(_summary(plan(*items), states, evidence)[0], "PARTIAL")

    def test_distinct_sums_and_lookup_fields(self):
        item = task(
            route="FRACFOCUS_AGENT.SV07",
            measures=[dict(field="reported_mass_lb", unit="lb")],
            named=["in_scope"],
            groups=[group("ingredient_name")],
        )
        query = self.query(item)
        self.assertIn("select distinct f.disclosure_id", query.reference)
        self.assertIn("f.ingredients_id is not null", query.reference)
        self.assertIn("s.is_placeholder = %s", query.reference)
        self.assertEqual(query.params, (False,))
        query.attest(query.semantic[0])
        with self.assertRaises(ValueError):
            self.resolve(dict(item, groups=[group("supplier")]))

    def test_future_unassigned_views_only_with_reviewed_mapping(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from ai.orchestration.capabilities import registry
        from ai.ci.render import render
        from ai.knowledge.authorization import ontology

        # Private test tree only. No release, signed mapping or population is published.
        with TemporaryDirectory() as tmp:
            base = Path(tmp) / "ai"
            (base / "agents").mkdir(parents=True)
            (base / "agents/registry.yaml").write_bytes(
                (ROOT / "ai/agents/registry.yaml").read_bytes()
            )
            (base / "orchestration").mkdir()
            policy = yaml.safe_load(
                (ROOT / "ai/orchestration/semantics.yaml").read_text()
            )

            def overlay(entries):
                policy["bindings_by_release"] = {T.release: entries}
                (base / "orchestration/semantics.yaml").write_text(
                    yaml.safe_dump(policy)
                )
                return registry(T, source=Path(tmp))

            def entry(*keys):
                return dict(
                    purpose="Separate synthetic grant fixture.", views=list(keys)
                )

            proposed = overlay(
                {
                    "DOCUMENTS_AGENT": entry("SV11"),
                    "CROSS_DOMAIN_AGENT": entry("SV13", "SV14", "SV15"),
                }
            )
            self.assertEqual(proposed["DOCUMENTS_AGENT"]["views"], ["SV11"])
            self.assertNotIn(
                "SV11",
                registry(Target("DEV", "R0007"), source=Path(tmp))["DOCUMENTS_AGENT"][
                    "views"
                ],
            )
            self.assertNotIn(
                "SV11",
                registry(Target("DEV", "R0020"), source=Path(tmp))["DOCUMENTS_AGENT"][
                    "views"
                ],
            )
            for bad in (
                {"DOCUMENTS_AGENT": entry("SV16a")},
                {"DATA_STEWARD_AGENT": entry("SV11")},
                {"CROSS_DOMAIN_AGENT": entry("SV01")},
                {"UNKNOWN_AGENT": entry("SV15")},
                {"DOCUMENTS_AGENT": entry("SV11"), "CROSS_DOMAIN_AGENT": entry("SV11")},
                {"DOCUMENTS_AGENT": dict(entry("SV11"), tools=["write"])},
            ):
                with self.assertRaises(PermissionError):
                    overlay(bad)
        mapping = ontology(T, ["oil"], date(2026, 12, 15))
        with patch(
            "ai.orchestration.capabilities.registry", return_value=deepcopy(proposed)
        ):
            files = render(T, ontology=mapping, native_skills=True)

        def spec(name):
            return yaml.safe_load(files[f"agents/{name}/agent_spec.yaml"])

        docs = spec("documents_agent")["tool_resources"]
        self.assertIn("documents_sv11", docs)
        self.assertNotIn("documents_resolve_well_id", docs)
        self.assertNotIn("documents_unit_convert", docs)
        self.assertTrue(
            {"cross_domain_sv13", "cross_domain_sv14", "cross_domain_sv15"}
            <= spec("cross_domain_agent")["tool_resources"].keys()
        )
        self.assertNotIn("agents/data_steward_agent/agent_spec.yaml", files)
        self.assertLessEqual(len(spec("toolset_agent")["tools"]), 25)
        self.assertTrue(
            all(
                len(v.encode()) <= 100000
                for k, v in files.items()
                if k.endswith("agent_spec.yaml")
            )
        )
