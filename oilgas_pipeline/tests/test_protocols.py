import io
import json
import unittest
import yaml
import duckdb

from ai.ci.semantic import Target
from ai.ci.render import render, read
from ai.evals.evaluate import equivalent, gate, retrieval, compare, CONDITIONS
from ai.mcp.contracts import application, remote, invoke, managed, connector
from ai.release.snapshot import digest
from ai.client import Snowflake


class Protocols(unittest.TestCase):
    def test_mcp(self):
        def send(req):
            return remote(req, {"dev:training:read"})

        listing = send(dict(jsonrpc="2.0", method="tools/list", id=1))["result"][
            "tools"
        ]
        sha = digest(listing)
        self.assertEqual(
            invoke(send, sha, "lookup_glossary", {"term": "TVD"})[0]["text"],
            "True vertical depth",
        )
        self.assertIn(
            "datum",
            invoke(send, sha, "get_reference", {"doc_id": "depth-v1"})[0]["text"],
        )
        with self.assertRaises(PermissionError):
            remote({}, set())
        with self.assertRaises(ValueError):
            invoke(send, "old", "get_reference", {})
        with self.assertRaises(PermissionError):
            invoke(send, sha, "execute_sql", {})
        self.assertIn(
            "error",
            send(
                dict(
                    jsonrpc="2.0",
                    method="tools/call",
                    id=2,
                    params={"name": "lookup_glossary", "arguments": {"term": "';"}},
                )
            ),
        )
        with self.assertRaises(ValueError):
            connector(Target("PROD", "R0001"), "https://example.org/mcp")
        self.assertNotIn("SQL", managed(Target("DEV", "R0001")))
        payload = json.dumps(dict(jsonrpc="2.0", method="tools/list", id=1)).encode()
        env = dict(REQUEST_METHOD="POST", PATH_INFO="/mcp", CONTENT_LENGTH=len(payload))
        env["wsgi.input"] = io.BytesIO(payload)
        status = []
        app = application(
            lambda token: {"dev:training:read"} if token == "test" else set()
        )
        app(env, lambda s, h: status.append(s))
        env["HTTP_AUTHORIZATION"] = "Bearer test"
        app(env, lambda s, h: status.append(s))
        self.assertEqual(status, ["403 Forbidden", "200 OK"])

    def test_packaging(self):
        for env in ["DEV", "PROD"]:
            target = Target(env, "R0002")
            for thin in [False, True]:
                bundle = render(target, thin=thin, native_skills=True)
                self.assertNotIn(
                    "GOLD_" + ("PROD" if env == "DEV" else "DEV"), str(bundle)
                )
                for name, data in bundle.items():
                    if not name.endswith(".yaml"):
                        continue
                    spec = yaml.safe_load(data)
                    self.assertEqual(
                        [x["tool_spec"]["name"] for x in spec["tools"]],
                        list(spec["tool_resources"]),
                    )
                    for child in (
                        spec["tool_resources"]
                        .get("specialists", {})
                        .get("subagents", [])
                    ):
                        self.assertTrue(child["name"].startswith(target.ai + "."))
                        self.assertIn(
                            "agents/"
                            + child["name"].split(".")[-1].lower()
                            + "/agent_spec.yaml",
                            bundle,
                        )
        with self.assertRaises(ValueError):
            render(Target("PROD", "R0001"), experiment="E6")

    def test_tools(self):
        tools = read("tools/registry.yaml")
        with duckdb.connect() as c:
            for tool, values, expected in [
                ("unit_convert", (1, "ft", "m"), 0.3048),
                ("unit_convert", (1, "ft", "psi"), None),
                ("calculate_water_cut", (1, 3), 0.75),
                ("calculate_water_cut", (0, 0), None),
                ("calculate_water_cut", (-1, 2), None),
            ]:
                cfg = tools[tool]
                query = (
                    "select "
                    + cfg["expression"]
                    + " from (select "
                    + ",".join("? as " + k for k in cfg["args"])
                    + ")"
                )
                self.assertEqual(c.execute(query, values).fetchone()[0], expected)

    def test_transport(self):
        client = Snowflake(
            "test.snowflakecomputing.com", "test", Target("DEV", "R0001")
        )
        client.post = lambda path, body: {"content": [path, body]}
        obj = client.agent(client.target.ai + ".VOLVE_AGENT", "VERSION$3", "oil?")
        self.assertIn("/versions/VERSION%243:run", obj["content"][0])
        with self.assertRaises(PermissionError):
            client.agent("OILGAS_GOLD_PROD.AI_R0001.VOLVE_AGENT", "LIVE", "oil?")
        with self.assertRaises(ValueError):
            client.agent(client.target.ai + ".VOLVE_AGENT", "VERSION$1", "oil?")

    def test_gates(self):
        self.assertFalse(equivalent([(None,)], [(0,)]))
        self.assertFalse(equivalent([("a", 100)], [("a", 100), (None, None)]))
        self.assertFalse(equivalent([(True,)], [(1,)]))
        self.assertEqual(retrieval(["a", "b"], ["a", "x"]), (0.5, 0.5))
        cases = [
            dict(
                id="a",
                routes=["VOLVE"],
                status="OK",
                require=["analyst"],
                forbid=["search"],
                ref="oil",
            )
        ]
        obs = {
            "a": dict(
                status="OK",
                scope="s",
                route="VOLVE",
                trace=["analyst"],
                rows=[(4,)],
                unit="Sm3",
                approved_query=True,
                query_id="query",
                violations=[],
            )
        }
        truth = {"oil": ("Sm3", [(4,)])}
        self.assertTrue(gate(cases, obs, truth, "s")[0])
        self.assertFalse(gate(cases, dict(obs, extra=obs["a"]), truth, "s")[0])
        obs["a"]["unit"] = "gal"
        self.assertFalse(gate(cases, obs, truth, "s")[0])
        self.assertFalse(gate(cases, {}, truth, "s")[0])
        records = [
            dict(
                case="a",
                rep=1,
                topology="flat",
                data="d",
                corpus="k",
                role="r",
                model="m",
                budget=5,
                rubric="g",
                temperature=0,
                experiment=e,
                seconds=0.3,
                score="PASS",
            )
            for e in CONDITIONS
        ]
        self.assertIsNone(compare(records)["E1"]["credits"])
        records[0]["data"] = "other"
        with self.assertRaises(ValueError):
            compare(records)
