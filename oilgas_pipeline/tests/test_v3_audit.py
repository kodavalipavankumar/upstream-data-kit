from copy import deepcopy
from datetime import date
from hashlib import sha256
from io import BytesIO
import json
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock
import yaml

from ai.ci.semantic import Target
from ai.evals.evaluate import equivalent, summary
from ai.evals.runtime import catalog, execute, matrix, reference_sql, assess
from ai.knowledge.catalog import Resolver
from ai.knowledge.citations import check
from ai.mcp.contracts import remote
from ai.mcp.transport import external, response, introspection
from ai.release.closure import CORE, order, validate_observed
from ai.release.package import package, bootstrap
from ai.release.snapshot import digest, canonical
from ai.control_plane.evidence import reconcile
from ops.account import identity, JOBS, full_access
from ops.validation import example_queries, context_input
from ops.corpus import NOTES
from ops.observe import parse_agent

DEV = Target("DEV", "R0002")
PROD = Target("PROD", "R0002")


class V3(TestCase):
    def test_graph(self):
        files, m = package(
            PROD, "a" * 64, "2026-12-14", thin=False, corpus="b" * 64, version="1.11.2"
        )
        self.assertIn("release_id", files["dbt.sql"])
        self.assertIn("--vars", files["dbt.sql"])
        graph = m["graph"]
        self.assertEqual(
            {PROD.ai + "." + v for v in CORE},
            set(graph[PROD.ai + ".MASTER_ORCHESTRATOR"]),
        )
        self.assertIn(PROD.ai + ".ORIGINALS", graph[PROD.ai + ".DOCUMENT_LINK"])
        self.assertTrue(all("GOLD_DEV" not in v for v in files.values()))
        self.assertEqual(len(example_queries(PROD)), 18)
        self.assertEqual(len(reference_sql(PROD)), 14)
        self.assertEqual(len([k for k in files if k.startswith("search/")]), 3)
        for k, v in files.items():
            if k.endswith(".yaml"):
                spec = yaml.safe_load(v)
                self.assertNotIn("mcp_servers", spec)
        for bad in ({"a": ["b"]}, {"a": ["b"], "b": ["a"]}):
            with self.assertRaises(ValueError):
                order(bad)
        with self.assertRaises(ValueError):
            validate_observed(dict(environment="PROD", commit=None), {}, {})

    def test_account(self):
        account, git, sql = bootstrap(PROD, "https://github.com/owner/repo.git")
        self.assertEqual(account.count("CREATE ROLE IF NOT EXISTS"), 15)
        self.assertNotIn("AUTO_RESUME=TRUE", account)
        self.assertIn("GIT_AUTH.READER", git)
        self.assertNotIn("GITHUB_READ_SECRET", git)
        self.assertNotIn("OILGAS_DEV", sql)
        self.assertEqual(sql.count("SELECT ON TABLE OILGAS_BRONZE."), 33)
        self.assertFalse(any("OILGAS_DEV_" in s for s in full_access(PROD)))
        jobs = [identity("owner/repo", "12", k) for k in JOBS]
        self.assertEqual(
            len({j[0].split("SUBJECT=")[1].split()[0] for j in jobs}), len(jobs)
        )
        with self.assertRaises(ValueError):
            identity("owner/repo'", "12", "sync")

    def test_matrix(self):
        cases, suites = catalog()
        jobs = list(matrix())
        self.assertEqual(len(cases), 60)
        self.assertEqual(len(suites["holdout"]), 10)
        from ai.evals.runtime import validate_matrix, ABLATION, SHARED

        validate_matrix(jobs)
        with self.assertRaises(ValueError):
            validate_matrix(jobs[:-1])
        self.assertEqual(len(jobs), 148)
        self.assertEqual(len(list(matrix(release=True))), 60)
        for key in ABLATION:
            self.assertEqual(
                {
                    j["experiment"]
                    for j in jobs
                    if j["case"] == key and j["topology"] == "router"
                },
                set("E" + str(i) for i in range(1, 7)),
            )
        for k in SHARED:
            self.assertEqual(
                {
                    j["topology"]
                    for j in jobs
                    if j["case"] == k and j["experiment"] == "E5"
                },
                {"direct", "router", "toolset", "explicit", "flat"},
            )
        self.assertEqual(len(set(map(digest, jobs))), len(jobs))
        self.assertFalse(equivalent([[True, 2]], [[1, 2]]))
        self.assertFalse(equivalent([[float("inf")]], [[float("inf")]]))
        self.assertFalse(equivalent([[1]], ["1"]))
        with self.assertRaises(ValueError):
            summary([dict(score="PASS", seconds=-1)])
        job = next(
            j for j in jobs if j["topology"] == "router" and j["experiment"] == "E5"
        )
        client = Mock(target=DEV)
        client.agent.return_value = {
            "status": "completed",
            "content": [{"type": "text", "text": "no proof"}],
        }
        budget = Mock()
        scope = dict(
            environment="DEV",
            release="R0002",
            persona="consumer",
            role="OILGAS_DEV_VALIDATOR",
            experiment="E5",
            principal="fixture",
            versions={"MASTER_ORCHESTRATOR": "VERSION$3"},
            reservation_milli=107,
            manifest="a" * 64,
            data="b" * 64,
            corpus="c" * 64,
            harness="d" * 64,
        )
        receipt, raw = execute(job, scope, client, budget, "op")
        budget.reserve.assert_called_once_with("op", "inference", 107)
        self.assertEqual(assess(job, scope, receipt, raw, {}, {}), "NOT_EVALUATED")
        with self.assertRaises(PermissionError):
            execute(job, dict(scope, role="ACCOUNTADMIN"), client, budget, "bad")
        with self.assertRaises(ValueError):
            execute(
                next(j for j in jobs if j["prior"] and j["experiment"] == "E5"),
                scope,
                client,
                budget,
                "bad",
            )

    def test_context(self):
        packet = Resolver(DEV).packet(
            ["water cut"], "production", {"structured"}, date(2026, 12, 14)
        )
        self.assertTrue(context_input(packet, canonical(packet).decode()))
        self.assertFalse(context_input(packet, "period_water_cut and a draft manual"))
        self.assertTrue(
            all(
                x["approval"] == "release-reviewed-v1"
                for x in Resolver(PROD).terms.values()
            )
        )
        self.assertEqual(len(Resolver(Target("PROD", "R0002")).terms), 11)
        self.assertFalse(Resolver(Target("PROD", "R0003")).terms)
        with self.assertRaises(ValueError):
            Resolver(DEV).packet(
                ["water cut", "water fraction"],
                "production",
                {"structured"},
                date(2026, 12, 14),
            )

    def test_citation(self):
        _, title, text = NOTES["depth"]
        chunk = digest(["depth", text])
        h = sha256(text.encode()).hexdigest()
        row = dict(
            doc_id="depth",
            revision_id="depth-v1",
            release_id="R0002",
            content_hash=h,
            title=title,
            location="paragraph 1",
            chunk_index=0,
            chunk_id=chunk,
            scope_name="knowledge",
            chunk_text=text,
            status="APPROVED",
        )
        label = f"{title} | document=depth | revision=depth-v1 | location=paragraph 1 | sha256={h} | chunk={chunk}"
        common = dict(doc_id="depth", doc_title=label, text=text)
        result = dict(
            status="success",
            content=[dict(json={"search_results": [dict(id="one", **common)]})],
        )
        annotation = dict(
            type="cortex_search_citation", index=1, search_result_id="one", **common
        )
        answer = dict(
            status="completed",
            content=[
                dict(type="tool_result", tool_result=result),
                dict(type="text", text="A", annotations=[annotation]),
            ],
        )

        def verify(raw=answer, **kwargs):
            params = dict(
                release="R0002",
                scopes={"knowledge"},
                revoked=set(),
                support={(chunk, text[:35])},
            )
            return check(raw, [row], lambda r: text.encode(), **(params | kwargs))

        self.assertEqual(verify(), [chunk])
        for args in (
            dict(release="R0001"),
            dict(scopes=set()),
            dict(revoked={h}),
            dict(revoked={chunk}),
        ):
            with self.assertRaises(PermissionError):
                verify(**args)
        for args in (dict(support=set()), dict(support={(chunk, "false")})):
            with self.assertRaises(ValueError):
                verify(**args)
        for key, value in [
            ("doc_id", chunk),
            ("doc_title", label.replace("depth-v1", "depth-v2")),
            ("text", "fabrication"),
            ("index", 9),
        ]:
            bad = deepcopy(answer)
            bad["content"][1]["annotations"][0][key] = value
            if key != "index":
                bad["content"][0]["tool_result"]["content"][0]["json"][
                    "search_results"
                ][0][key] = value
            with self.assertRaises(ValueError):
                verify(bad)

    def test_mcp(self):
        class Reply:
            headers = {"Mcp-Session-Id": "trial"}

            def __init__(self, payload):
                self.status_code = 200 if payload else 202
                self.raw = self
                self.buffer = BytesIO(
                    ("event: message\ndata: " + json.dumps(payload) + "\n\n").encode()
                )

            def read(self, n, decode_content):
                return self.buffer.read(n)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

        methods = []

        def post(url, **kw):
            self.assertFalse(kw["allow_redirects"])
            if methods:
                self.assertEqual(kw["headers"]["Mcp-Session-Id"], "trial")
            methods.append(kw["json"]["method"])
            return Reply(remote(kw["json"], {"dev:training:read"}))

        self.assertEqual(
            external(
                DEV,
                "https://training.example.org/mcp",
                "fixture",
                "lookup_glossary",
                {"term": "TVD"},
                post=post,
            )[0]["text"],
            "True vertical depth",
        )
        self.assertEqual(
            methods,
            ["initialize", "notifications/initialized", "tools/list", "tools/call"],
        )
        for url in [
            "http://host/mcp",
            "https://127.0.0.1/mcp",
            "https://foo.snowflakecomputing.com/mcp",
        ]:
            with self.assertRaises(ValueError):
                external(DEV, url, "fixture", "get_reference", {}, post=post)
        msg = b'data: {"jsonrpc":"2.0","id":1,"result":{}}\n\n'
        for invalid in (msg + msg, b"data: {}\n", b"{}"):
            with self.assertRaises(ValueError):
                response(invalid, 1)
        with self.assertRaises(ValueError):
            response(msg, 2)

    def test_oauth(self):
        provider = "https://issuer.example.org/check"
        resource = "https://training.example.org/mcp"
        accepted = dict(
            active=True,
            sub="user",
            exp=4102444800,
            scope="dev:training:read",
            aud=resource,
        )

        def verify(changes):
            from unittest.mock import MagicMock

            post = MagicMock()
            reply = post.return_value.__enter__.return_value
            reply.status_code = 200
            reply.raw.read.return_value = canonical(accepted | changes)
            return introspection(provider, resource, "app", "fixture", post=post)(
                "test"
            )

        self.assertEqual(verify({}), {"dev:training:read"})
        for bad in [
            dict(active=False),
            dict(exp=0),
            dict(aud="elsewhere"),
            dict(sub=""),
        ]:
            with self.assertRaises(PermissionError):
                verify(bad)

    def test_review_and_readback(self):
        from unittest.mock import patch
        from tempfile import TemporaryDirectory
        from pathlib import Path
        from ops.corpus import register
        from ops.validation import readback_sql

        run = Mock(role="OILGAS_RELEASE_OWNER")
        run.sql.return_value.fetchone.return_value = (0,)
        run.sql.return_value.rowcount = 1
        note = NOTES["depth"][2]
        h = sha256(note.encode()).hexdigest()
        entry = dict(
            doc="depth",
            title="depth",
            content_hash=h,
            address=h + "/depth.txt",
            revision="depth-v1",
            domain="drilling",
            scope="knowledge",
        )
        decision = dict(
            title="depth",
            reviewer="fixture",
            publisher="test",
            license="fixture",
            status="APPROVED",
            reason="offline test",
            effective="2026-12-14",
        )
        review = dict(
            environment="PROD",
            release="R0002",
            source="a" * 64,
            corpus=digest([entry]),
            decisions={"depth": decision},
        )
        with (
            TemporaryDirectory() as tmp,
            patch("ops.corpus.OUT", Path(tmp)),
            patch("ops.corpus.corpus", return_value=[entry]),
        ):
            with self.assertRaises(PermissionError):
                register(run, PROD, "a" * 64)
            run.sql.assert_not_called()
            run.sql.return_value.fetchall.return_value = [
                ("depth-v1", h, digest(["depth", note]), 1, "paragraph 1", 0, note)
            ]
            self.assertEqual(
                register(run, PROD, "a" * 64, review=review, approved=digest(review)),
                [entry],
            )
            self.assertFalse(
                any(
                    "REFERENCE_CHUNKS" in call.args[0]
                    and call.args[0].startswith("insert")
                    for call in run.sql.call_args_list
                )
            )
        checks = dict(readback_sql(PROD))
        self.assertEqual(len(checks), 44)
        self.assertTrue(
            all(
                "GOLD_DEV" not in sql
                and ";" not in sql
                and sql.lower().startswith(("select ", "show ", "list ", "describe "))
                for sql in checks.values()
            )
        )

    def test_recovery(self):
        run = SimpleNamespace(role="OILGAS_PROD_PROMOTE")

        def probe(active, history):
            cur = Mock()
            run.sql = Mock(return_value=cur)
            cur.fetchone.return_value = ("actor", run.role)
            cur.fetchall.side_effect = [[active], history]
            return reconcile(run, "attempt")

        prior = ("R0001", "R0002", "b")
        prepare = (*prior, "PREPARE")
        self.assertEqual(
            probe(("R0001", "a", "attempt"), [prepare]), "RECHECK_SMOKE_OR_ABORT"
        )
        self.assertEqual(
            probe(("R0002", "b", None), [prepare, (*prior, "COMMIT")]),
            "VERIFY_CONSUMER_OR_ROLL_BACK",
        )
        with self.assertRaises(ValueError):
            probe(("R0002", "b", "competing"), [prepare])

    def test_router(self):
        child = DEV.ai + ".VOLVE_AGENT"
        tool = dict(name="agent_router", type="agent_router", tool_use_id="t")
        raw = dict(
            content=[
                dict(
                    type="tool_use",
                    tool_use=dict(**tool, input={"subagent_name": child}),
                ),
                dict(
                    type="tool_result",
                    tool_result=dict(
                        **tool,
                        status="success",
                        content=[
                            {
                                "type": "json",
                                "json": dict(
                                    subagent_name=child,
                                    request_id="child",
                                    text="suspended",
                                ),
                            }
                        ],
                    ),
                ),
            ]
        )
        with self.assertRaises(ValueError):
            parse_agent(
                raw,
                target=DEV,
                role="consumer",
                request="parent",
                allowed={"agent_router": "agent_router"},
                verify_query=lambda _: None,
            )
