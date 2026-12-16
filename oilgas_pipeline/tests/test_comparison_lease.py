"""Exercise the real local parameter path without dispatching a Snowflake query."""

from contextlib import ExitStack, contextmanager
from time import monotonic
from unittest.mock import Mock, patch
import os
import unittest

from ai.release.snapshot import digest
from ops import comparisons
from ops.session import Run


class Lease(unittest.TestCase):
    def test_dev_scope_cannot_mix_or_reuse_other_review(self):
        from ops.lab import dev_review

        manifest = dict(
            environment="DEV",
            release="R0011",
            source=digest("gold"),
            corpus=digest("papers"),
            commit="a" * 40,
            config={"as_of": "2026-01-01", "review_digest": digest("authority")},
            rendered={
                "knowledge/authorization.json": digest(
                    {"authority": digest("authority")}
                ),
                "knowledge/ontology.json": digest({"domain": "DEV"}),
            },
        )
        data = {
            "OILGAS_REVIEW_JSON": "ambient",
            "OILGAS_REVIEW_KEY": "other",
            "OILGAS_DEV_REVIEW_KEY": "dedicated",
        }
        with patch.dict(os.environ, data, clear=True):
            # No DEV file or JSON. Even though the default JSON is populated,
            # no part of the default authority may be used.
            with self.assertRaisesRegex(PermissionError, "one protected review"):
                dev_review(manifest)
            with patch(
                "ai.knowledge.authorization.from_environment",
                return_value=(
                    {"ontology": {"domain": "DEV"}},
                    {"authority": digest("authority")},
                ),
            ) as read:
                os.environ["OILGAS_DEV_REVIEW_JSON"] = "dev"
                dev_review(manifest)
                self.assertEqual(
                    read.call_args.kwargs["env"],
                    dict(OILGAS_REVIEW_JSON="dev", OILGAS_REVIEW_KEY="dedicated"),
                )
                del (
                    os.environ["OILGAS_DEV_REVIEW_JSON"],
                    os.environ["OILGAS_DEV_REVIEW_KEY"],
                )
                dev_review(manifest)
                self.assertIsNone(read.call_args.kwargs["env"])
                with self.assertRaises(PermissionError):
                    dev_review(dict(manifest, environment="PROD"))

    def test_server_side_binding_preserves_literals(self):
        run = comparisons.Bound.__new__(comparisons.Bound)
        statement = (
            """select ai_complete(%s,%s), '%sample%', 'it''s %s', "literal%s", '%%'"""
        )
        args = ("model", "private example")
        with patch.object(Run, "sql") as submit:
            run.sql(statement, params=args)
        submit.assert_called_once_with(
            """select ai_complete(?,?), '%sample%', 'it''s %s', "literal%s", '%'""",
            None,
            args,
        )
        self.assertNotIn(args[1], submit.call_args.args[0])

    def test_actual_explicit_adapter_holds_and_bounds_charge(self):
        now = monotonic()
        identities = []
        hold = Mock(id=digest("reserved"), deadline=now + 35)
        scope = dict(
            experiment="E5",
            release="R0011",
            role="OILGAS_DEV_VALIDATOR",
            model="model",
            principal="OILGAS_DEV_VALIDATOR_SVC",
            versions={"E5_AGENT": "VERSION$2"},
        )
        cfg = dict(
            release="R0011",
            source=digest("source"),
            corpus=digest("corpus"),
            config=dict(review_digest=digest("review"), as_of="2026-01-01"),
        )

        @contextmanager
        def connection(**kw):
            self.assertEqual(kw["paramstyle"], "qmark")
            self.assertFalse(kw["session_parameters"]["USE_CACHED_RESULT"])
            yield Mock()

        @contextmanager
        def lease(op, feature, **args):
            identities.append([op, feature, args])
            yield hold
            identities.append("closed")

        async def ask(engine, question, day, timeout):
            with engine.session() as run:
                engine.check(run)
                result = engine.reserve("planning", "request")
                self.assertIs(result, hold)
                self.assertEqual(run.deadline, hold.deadline)
                run.sql("select ai_complete(%s,%s)", params=("model", question))
                return {"type": "test"}

        def submit(sql, label=None, params=None):
            if "ai_complete" in sql:
                self.assertEqual(sql, "select ai_complete(?,?)")
                self.assertEqual(params, ("model", "example"))
            if sql.startswith("select current_account"):
                return Mock(
                    fetchone=lambda: ("trial", scope["role"], scope["principal"])
                )
            if sql.startswith("select current_user"):
                return Mock(fetchone=lambda: (scope["principal"], scope["role"]))
            return Mock()

        with (
            ExitStack() as windows,
            patch.dict(os.environ, SNOWFLAKE_ACCOUNT="trial", OILGAS_LOCATOR="trial"),
            patch.object(
                comparisons.allowance, "status", return_value=dict(limit_milli=900)
            ),
            patch.object(comparisons.allowance, "lease", lease),
            patch.object(comparisons.sf, "connect", connection),
            patch.object(
                comparisons, "defaults", return_value={"E5_AGENT": "VERSION$2"}
            ),
            patch.object(comparisons.Investigation, "ask", ask),
            patch.object(Run, "sql", side_effect=submit),
            patch.object(Run, "__init__", return_value=None),
        ):
            budget = comparisons.Budget("a" * 40, windows)
            with self.assertRaises(PermissionError):
                budget.reserve("lost", "inference", 350)
            execute = comparisons.explicit(
                scope, Mock(deadline=now + 100), b"", cfg, {}, {}, {"E5_AGENT": {}}
            )
            with ExitStack() as charges:
                budget.charges = charges
                self.assertEqual(
                    execute("example", budget, "test", None), {"type": "test"}
                )
            self.assertEqual(
                identities,
                [
                    [
                        digest(["test", "planning", "request"]),
                        "planning",
                        dict(binding="a" * 40, category="inference", minimum=100),
                    ],
                    "closed",
                ],
            )

    def test_real_parent_permit_cannot_substitute_another_observed_tool(self):
        v = dict(
            tool_use_id="x",
            name="system_execute_sql",
            type="system_execute_sql",
            input={},
        )
        record = dict(
            v,
            status="success",
            content=[
                {
                    "type": "json",
                    "json": {
                        "query_id": "sql",
                        "sql": "select 1",
                        "result_set": {
                            "resultSetMetaData": {"numRows": 1},
                            "data": [["1"]],
                        },
                    },
                }
            ],
        )
        job = dict(topology="direct")
        event = dict(
            scope=dict(versions={"A": "VERSION$3"}),
            observed=dict(children=[]),
            raw=dict(
                content=[
                    {"type": "tool_use", "tool_use": v},
                    {"type": "tool_result", "tool_result": record},
                ]
            ),
        )
        import hashlib

        statement = dict(
            sql_hash=hashlib.sha256(b"select 1").hexdigest(),
            source_rows=digest([["1"]]),
        )
        proof = dict(
            native=dict(endpoint="DEV.A!VERSION$3"),
            observation=dict(query_id="sql"),
            verified_queries={"sql": statement},
        )
        comparisons._bind_tools(job, event, proof)
        record["name"] = "tampered"
        with self.assertRaises(PermissionError):
            comparisons._bind_tools(job, event, proof)
        record["name"] = v["name"]
        statement["source_rows"] = digest([["2"]])
        with self.assertRaises(PermissionError):
            comparisons._bind_tools(job, event, proof)
